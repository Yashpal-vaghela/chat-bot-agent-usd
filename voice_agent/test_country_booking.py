import base64
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from voice_agent.ai.conversation_manager import ConversationManager, extract_travel_destination_request
from voice_agent.ai.session_manager import Session
from voice_agent.gemini.client import GeminiClient, LIVE_CONTEXT_TRIGGER_TOKENS, VOICE_LANGUAGE_NAMES
from voice_agent.services import appointment_service as _svc
from voice_agent.services.appointment_service import sync_lead_to_api_endpoint
from voice_agent.utils import country_utils as countries


# Bookings are saved only by the consultation API: tests never post to the real endpoint. This stand-in answers
# like the API (a new id for a new lead, the same id for an update/cancel) and remembers the lead like the real call.
_FAKE_API_IDS = iter(range(1001, 100000))


def _fake_consult_api(payload):
    if (payload.get("is_update") or payload.get("is_cancel")) and payload.get("api_id"):
        ret_id = payload["api_id"]
    else:
        ret_id = next(_FAKE_API_IDS)
    payload["api_id"] = payload["local_api_id"] = ret_id
    _svc._remember_api_lead(payload, ret_id)
    return ret_id


patch.object(_svc, "sync_lead_to_api_endpoint", side_effect=_fake_consult_api).start()


class CountryRulesTests(unittest.TestCase):
    def test_exact_postal_directory_takes_precedence_over_zip_center(self):
        request = httpx.Request("GET", "https://example.test")
        area = httpx.Response(200, request=request, json=[{
            "addresstype": "postcode", "address": {"country_code": "us", "postcode": "90210", "city": "Los Angeles"},
        }])
        record = {"post code": "90210", "country abbreviation": "US", "places": [{"place name": "Beverly Hills"}]}
        for country, postal, expected in (("US", "90210", "Beverly Hills"), ("DE", "90210", "Los Angeles"),
                                          ("US", "90211", "Los Angeles")):
            directory = httpx.Response(200, request=request, json={**record, "country abbreviation": country, "post code": postal})
            with self.subTest(country=country, postal=postal), patch.dict(countries._POSTAL_CITY_CACHE, clear=True), \
                    patch.object(httpx.Client, "get", side_effect=[area, directory]):
                self.assertEqual(countries.lookup_postal_places("90210", "US"), (expected,))

    def test_international_questions_and_retries_cover_each_voice_language(self):
        for key in ("country_unclear", "ask_postal", "postal_invalid", "ask_phone", "phone_invalid"):
            for lang in VOICE_LANGUAGE_NAMES:
                with self.subTest(question=key, language=lang):
                    prompt = countries.intl_text(key, lang, "BR")
                    self.assertTrue(prompt)
                    if lang != "en":
                        self.assertNotEqual(prompt, countries.intl_text(key, "en", "BR"))

    def test_phone_display_preserves_digits_and_separates_calling_code(self):
        for raw, display in (
            ("+41791234567", "+41 791234567"),
            ("+639171234567", "+63 9171234567"),
            ("+12015550123", "+1 2015550123"),
            ("+41 791234567", "+41 791234567"),
            ("7984265299", "7984265299"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(countries.format_phone_for_display(raw), display)

    def test_external_lead_payload_includes_display_space(self):
        payload = {"phone": "+41791234567", "country_code": "CH", "api_id": 123, "is_update": True}
        with patch("voice_agent.services.appointment_service.httpx.Client") as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value = httpx.Response(200, json={"data": {"id": 123}})
            self.assertEqual(sync_lead_to_api_endpoint(payload), 123)
        self.assertEqual(post.call_args.kwargs["json"]["phone"], "+41 791234567")
        self.assertEqual(post.call_args.kwargs["json"]["id"], 123)
        self.assertEqual(payload["phone"], "+41791234567")

        with patch("voice_agent.services.appointment_service.httpx.Client") as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value = httpx.Response(201, json={"data": {"id": 123}})
            sync_lead_to_api_endpoint({"phone": "7984265299", "country_code": "IN"})
        self.assertEqual(post.call_args.kwargs["json"]["phone"], "+91 7984265299")

    def test_existing_and_international_formats(self):
        examples = (
            ("IN", "380001", "7984265299", "7984265299"),
            ("US", "10001", "+1 (201) 555-0123", "2015550123"),
            ("GB", "SW1A 1AA", "07400 123456", "7400123456"),
            ("PK", "54000", "0301 2345678", "3012345678"),
            ("RU", "101000", "8 (912) 345-67-89", "9123456789"),
            ("TH", "10110", "081 234 5678", "812345678"),
            ("TH", "50200", "0066 81 234 5678", "812345678"),
        )
        for code, postal, phone, national in examples:
            with self.subTest(code=code, postal=postal):
                self.assertEqual(countries.extract_postal(f"My postal code is {postal}.", code), postal)
                self.assertEqual(countries.normalize_phone(phone, code), national)
        self.assertFalse(countries.has_postal_code("AE"))
        self.assertEqual(countries.resolve_country("thai land"), "TH")
        self.assertEqual(countries.resolve_country("rassui"), "RU")
        self.assertEqual(countries.phone_digits_hint("RU"), "10")
        self.assertEqual(countries.phone_digits_hint("TH"), "9")

    def test_does_not_extract_a_subset_of_a_postal_code_or_phone(self):
        self.assertIsNone(countries.extract_postal("My postal code is 10110 9", "TH"))
        self.assertIsNone(countries.extract_postal("101000", "TH"))
        self.assertIsNone(countries.extract_postal("10110", "RU"))
        self.assertIsNone(countries.normalize_phone("+7 9123456789", "TH"))
        self.assertIsNone(countries.normalize_phone("+44 812345678", "TH"))
        self.assertIsNone(countries.normalize_phone("08123456789", "TH"))
        self.assertIsNone(countries.normalize_phone("08123456 then 78", "TH"))

    def test_lookup_requires_exact_country_and_postal_code_and_retries_after_failure(self):
        responses = [
            httpx.Response(200, json=[
                {"address": {"country_code": "us", "postcode": "10110", "city": "Wrong country"}},
                {"address": {"country_code": "th", "postcode": "10100", "city": "Wrong code"}},
            ]),
            httpx.Response(404),
            httpx.Response(200, json=[
                {"address": {"country_code": "th", "postcode": "10110", "city": "Bangkok"}},
            ]),
        ]
        with patch.dict(countries._POSTAL_CITY_CACHE, clear=True):
            with patch.object(httpx.Client, "get", side_effect=responses) as get:
                for response in responses:
                    response.request = httpx.Request("GET", "https://example.test")
                self.assertEqual(countries.lookup_postal_city("10110", "TH"), "")
                self.assertEqual(countries.lookup_postal_city("10110", "TH"), "Bangkok")
                self.assertEqual(countries.lookup_postal_city("10110", "TH"), "Bangkok")
                self.assertEqual(get.call_count, 3)


class CountryBookingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session()
        self.session.current_language = "en-IN"
        self.session.user_name = "Test Patient"
        self.session.user_concern = "Tooth spacing"
        self.session.consultation_agreed = True
        self.session.asking_for_field = "country"
        self.session.booking_slots.update(first_name="Test", last_name="Patient", message="Tooth spacing")
        self.send = AsyncMock()
        self.gemini = GeminiClient(self.session, self.send, AsyncMock())
        self.conversation = ConversationManager(self.session, self.send, self.gemini)
        self.gemini.conversation_manager = self.conversation

    async def chat(self, answer):
        self.session.current_voice_turn_id += 1
        await self.conversation.stream_chat_text_response(answer, self.session.get_history_turns(), "")
        return next(call.args[0]["botText"] for call in reversed(self.send.await_args_list)
                    if call.args[0].get("type") == "reply_complete")

    async def test_mexico_postal_catalog_uses_shared_municipality_in_voice_booking(self):
        self.gemini.set_patient_location({"country": "Mexico"})
        self.session.current_voice_turn_id += 1
        url = "https://sepomex.kurenn.dev/api/v1/zip_codes"
        response = httpx.Response(200, request=httpx.Request("GET", url), json={
            "meta": {"pagination": {"total_pages": 1}},
            "zip_codes": [
                {"d_codigo": "68297", "d_asenta": "La Trinidad", "d_ciudad": None, "d_mnpio": "Santa María del Tule"},
                {"d_codigo": "68297", "d_asenta": "El Coralillo", "d_ciudad": None, "d_mnpio": "Santa María del Tule"},
                {"d_codigo": "68298", "d_ciudad": "Other city"},
            ],
        })
        with patch.dict(countries._POSTAL_CITY_CACHE, clear=True), patch.object(httpx.Client, "get", return_value=response) as get:
            reply = self.gemini.set_patient_location({"postal_code": "68297"})
        get.assert_called_once_with(url, params={"zip_code": "68297", "per_page": 200, "page": 1})
        self.assertEqual(reply["status"], "confirm_city")
        self.assertIn("Santa María del Tule", reply["say_now"])
        self.assertFalse(self.session.booking_slots["city"])
        self.session.current_voice_turn_id += 1
        confirmed = self.gemini.set_patient_location({"confirmation": "yes"})
        self.assertEqual((confirmed["city"], confirmed["postal_code"]), ("Santa María del Tule", "68297"))

    async def test_shared_postcode_chat_preserves_all_directory_choices_for_voice_selection(self):
        await self.chat("Germany")
        request = httpx.Request("GET", "https://example.test")
        area = httpx.Response(200, request=request, json=[{
            "type": "postal_code", "address": {"country_code": "de", "postcode": "01945", "town": "Ruhland"},
        }])
        places = ["Kroppen", "Schwarzbach", "Hermsdorf", "Guteborn", "Grünewald", "Ruhland"]
        directory = httpx.Response(200, request=request, json={"country abbreviation": "DE", "post code": "01945",
                                   "places": [{"place name": name} for name in places]})
        with patch.dict(countries._POSTAL_CITY_CACHE, clear=True), patch.object(httpx.Client, "get", side_effect=[area, directory]):
            question = await self.chat("01945")
            self.assertIn("Kroppen", question)
            self.assertIn("01945", question)
            self.assertFalse(self.session.booking_slots["city"])
            self.assertIn("Kroppen", await self.chat("yes"))
            self.session.current_voice_turn_id += 1
            reply = self.gemini.set_patient_location({"city": "Grunewald"})
        self.assertEqual((reply["city"], reply["postal_code"]), ("Grünewald", "01945"))
        self.assertEqual(self.session.asking_for_field, "phone")

    async def test_voice_name_captions_do_not_choose_reply_language(self):
        self.session.consultation_agreed = False
        self.session.asking_for_field = None
        socket = AsyncMock()
        self.session.gemini_ws = socket
        socket.__aiter__.return_value = [json.dumps({"serverContent": content}) for content in (
            {"inputTranscription": {"text": "निखिल"}},
            {"outputTranscription": {"text": "[hi-IN] धन्यवाद निखिल।"}},
            {"turnComplete": True},
        )]
        await self.gemini.gemini_recv_loop(socket)
        self.assertEqual(self.session.current_language, "en-IN")
        self.assertFalse(self.session.is_language_established)

    async def test_heard_language_applies_before_booking_tool_in_same_turn(self):
        socket = AsyncMock()
        self.session.gemini_ws = socket
        socket.__aiter__.return_value = [json.dumps(frame) for frame in (
            {"serverContent": {"inputTranscription": {"text": "My name is Nikhil"}}},
            {"toolCall": {"functionCalls": [
                {"name": "set_patient_location", "id": "location", "args": {"country": "Brazil"}},
                {"name": "set_reply_language", "id": "language", "args": {
                    "language": "hi", "spoken_phrase": "mera naam Nikhil hai", "language_cue": "mera naam",
                }},
            ]}},
        )]
        await self.gemini.gemini_recv_loop(socket)
        results = {
            item["id"]: item["response"]["result"] for call in socket.send.await_args_list
            for item in json.loads(call.args[0]).get("toolResponse", {}).get("functionResponses", [])
        }
        self.assertEqual(results["language"]["reply_language"], "hi-IN")
        self.assertEqual(results["location"]["say_now"], countries.intl_text("ask_postal", "hi", "BR"))
        self.assertEqual(self.session.booking_slots["country_code"], "BR")
        self.assertTrue(self.session.is_language_established)
        for phrase, cue in (("yes", "yes"), ("OK", "ok"), ("yes ok yes", "yes"), ("Nikhil", "nikhil"),
                            ("Nikhil Kumar Joshi", ""), ("394130", "394130")):
            with self.subTest(phrase=phrase):
                result = self.gemini.set_reply_language({"language": "en", "spoken_phrase": phrase, "language_cue": cue})
                self.assertEqual(result["reply_language"], "hi-IN")
        result = self.gemini.set_reply_language({"language": "en", "spoken_phrase": "English please", "language_cue": "English"})
        self.assertEqual(result["reply_language"], "en-IN")

    async def test_switching_language_at_city_confirmation_keeps_booking_and_localizes_phone(self):
        self.session.current_language = "hi-IN"
        self.session.booking_slots.update(country="Brazil", country_code="BR", pincode="20040-002")
        self.session.pending_intl_city = "Rio de Janeiro"
        self.session.asking_for_field = "intl_city_confirm"
        socket = AsyncMock()
        self.session.gemini_ws = socket
        socket.__aiter__.return_value = [json.dumps({"toolCall": {"functionCalls": [
            {"name": "set_patient_location", "id": "city", "args": {"confirmation": "yes"}},
            {"name": "set_reply_language", "id": "lang", "args": {
                "language": "ta", "spoken_phrase": "நான் அங்கே வசிக்கிறேன்", "language_cue": "நான் அங்கே",
            }},
        ]}})]
        await self.gemini.gemini_recv_loop(socket)
        results = {
            item["id"]: item["response"]["result"] for call in socket.send.await_args_list
            for item in json.loads(call.args[0]).get("toolResponse", {}).get("functionResponses", [])
        }
        self.assertEqual(results["city"]["say_now"], countries.intl_text("ask_phone", "ta", "BR"))
        self.assertEqual(self.session.booking_slots["city"], "Rio de Janeiro")
        self.assertEqual(self.session.booking_slots["pincode"], "20040-002")
        await self.gemini.request_spoken_correction("Ask the patient to repeat their number.")
        self.assertIn("ta-IN", json.loads(socket.send.await_args.args[0])["realtimeInput"]["text"])

    async def test_chat_confirms_thai_city_then_validates_mobile_before_review(self):
        self.assertIn("5-digit postal code", await self.chat("Thailand"))
        self.assertIn("5-digit postal code", await self.chat("101000"))
        with patch.object(countries, "lookup_postal_places", return_value=("Chiang Mai",)) as lookup:
            self.assertIn("Chiang Mai", await self.chat("50200"))
        lookup.assert_called_once_with("50200", "TH")
        self.assertFalse(self.session.booking_slots["city"])
        self.assertIn("9-digit Thailand mobile number", await self.chat("yes"))
        self.assertIn("valid Thailand mobile number", await self.chat("+7 9123456789"))
        review = await self.chat("081 234 5678")
        self.assertIn("+66812345678", review)
        self.assertIn("50200", review)
        self.assertEqual(self.session.last_review_summary_slots["city"], "Chiang Mai")

    async def test_voice_russia_keeps_country_and_waits_for_city_confirmation(self):
        def location(**args):
            self.session.current_voice_turn_id += 1
            return self.gemini.set_patient_location(args)

        self.assertIn("6-digit postal code", location(country="Russia")["say_now"])
        with patch.object(countries, "lookup_postal_places", return_value=("Moscow",)) as lookup:
            reply = location(country="India", postal_code="101000", city="Delhi")
        lookup.assert_called_once_with("101000", "RU")
        self.assertEqual(reply["status"], "confirm_city")
        self.assertIn("Moscow", reply["say_now"])
        self.assertFalse(self.session.booking_slots["city"])
        self.session.current_user_transcription = "no"
        self.session.asking_for_field = "phone"
        self.assertIn("10-digit Russia mobile number", location(country="Russia", confirmation="yes")["say_now"])
        self.session.current_voice_turn_id += 1
        self.session.current_user_transcription = "8 (912) 345-67-80"
        review = await self.gemini.prepare_review_summary({"phone": "8 (912) 345-67-89"})
        self.assertEqual(review["status"], "ok")
        self.assertEqual(self.session.last_review_summary_slots["phone"], "+79123456789")
        self.assertEqual(self.session.last_review_summary_slots["city"], "Moscow")

    async def test_brazil_cep_lookup_retry_city_confirmation_and_review(self):
        self.assertIn("8-digit CEP", await self.chat("Brazil"))
        self.assertIn("8-digit CEP", await self.chat("Rio de Janeiro"))
        with patch.object(countries, "lookup_postal_places", return_value=()):
            self.assertIn("8-digit CEP", await self.chat("99999000"))
        self.assertFalse(self.session.booking_slots["pincode"])
        url = "https://viacep.com.br/ws/20040002/json/"
        response = httpx.Response(200, request=httpx.Request("GET", url), json={
            "cep": "20040-002", "localidade": "Rio de Janeiro", "bairro": "Centro",
        })
        with patch.dict(countries._POSTAL_CITY_CACHE, clear=True), patch.object(httpx.Client, "get", return_value=response) as get:
            self.assertIn("Rio de Janeiro", await self.chat("CEP 20040-002"))
            get.assert_called_once_with(url)
        self.assertFalse(self.session.booking_slots["city"])
        self.assertIn("Brazil mobile number", await self.chat("yes"))
        self.assertIn("20040-002", await self.chat("21987654321"))

    async def test_legacy_brazil_city_without_cep_cannot_submit(self):
        from voice_agent.services.appointment_service import submit_consultation_appointment
        self.session.booking_slots.update(country="Brazil", country_code="BR", city="Rio de Janeiro", phone="+5521987654321")
        result = await self.gemini.prepare_review_summary({"phone": "21987654321"})
        self.assertEqual(result["missing"], "intl_postal")
        with patch("voice_agent.services.appointment_service.sync_lead_to_api_endpoint") as sync:
            result = await submit_consultation_appointment(dict(self.session.booking_slots))
        self.assertEqual(result["missing_field"], "pincode")
        sync.assert_not_called()
        self.session.current_voice_turn_id += 1
        with patch.object(countries, "lookup_postal_places", return_value=("Rio de Janeiro",)):
            self.assertEqual(self.gemini.set_patient_location({"postal_code": "20040002"})["status"], "confirm_city")

    async def test_voice_booking_completes_partial_gujarati_phone_question(self):
        self.session.current_language = "gu-IN"
        self.session.booking_slots.update(country="Brazil", country_code="BR", pincode="20040-002")
        self.session.pending_intl_city = "Rio de Janeiro"
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps(frame) for frame in (
            {"toolCall": {"functionCalls": [{"name": "set_patient_location", "id": "city", "args": {"confirmation": "yes"}}]}},
            {"serverContent": {"outputTranscription": {"text": "આભાર!"}, "generationComplete": True}},
            {"serverContent": {"turnComplete": True}},
        )]
        await self.gemini.gemini_recv_loop(socket)
        replies = [c.args[0]["botText"] for c in self.send.await_args_list if c.args[0]["type"] == "reply_complete"]
        self.assertEqual(replies, [countries.intl_text("ask_phone", "gu", "BR")])
        self.assertEqual(self.session.booking_slots["city"], "Rio de Janeiro")
        self.assertFalse(self.session.booking_slots["phone"])

    async def test_booking_audio_loop_stops_and_next_reply_plays(self):
        self.session.booking_slots.update(country="Brazil", country_code="BR")
        audio = {"modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(bytes(9600)).decode()}}]}}
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"serverContent": frame}) for frame in (
            {"outputTranscription": {"text": "Thanks. 00000000"}, **audio},
            {"outputTranscription": {"text": "00000000"}, **audio},
            {**audio, "turnComplete": True},
            {"outputTranscription": {"text": "Please repeat your CEP."}, **audio, "turnComplete": True},
        )]
        await self.gemini.gemini_recv_loop(socket)
        events = [call.args[0] for call in self.send.await_args_list]
        self.assertEqual(sum(e["type"] == "stop_booking_audio" for e in events), 1)
        self.assertEqual(sum(e["type"] == "audio_chunk" for e in events), 2)
        self.assertEqual([e["botText"] for e in events if e["type"] == "reply_complete"], ["Thanks.", "Please repeat your CEP."])

    async def test_booking_stops_excess_audio_after_a_normal_caption(self):
        self.session.booking_slots.update(country="Brazil", country_code="BR")
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"serverContent": {
            "outputTranscription": {"text": "Please repeat your CEP."},
            "modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(bytes(36 * 48000)).decode()}}]},
            "turnComplete": True,
        }})]
        await self.gemini.gemini_recv_loop(socket)
        events = [call.args[0] for call in self.send.await_args_list]
        self.assertTrue(any(event["type"] == "stop_booking_audio" for event in events))
        self.assertEqual(next(event["botText"] for event in events if event["type"] == "reply_complete"), "Please repeat your CEP.")

    async def test_late_caption_repair_targets_only_original_reply(self):
        self.session.add_transcript_turn("model", "આભાર!")
        entry = self.session.transcript_history[-1]
        self.session.add_transcript_turn("user", "yes")
        slots = dict(self.session.booking_slots)
        recovered = "આભાર! તમારો મોબાઇલ નંબર જણાવશો?"
        with patch("voice_agent.gemini.client.transcribe_voice_data", return_value=recovered):
            await self.gemini._repair_booking_caption(b"pcm", "gu-IN", entry, 0, "caption1")
        self.assertEqual(self.session.transcript_history, [("model", recovered), ("user", "yes")])
        self.assertEqual(self.session.booking_slots, slots)
        self.send.assert_awaited_with({"type": "booking_caption", "text": recovered, "captionId": "caption1"})

    async def test_live_audio_country_wins_over_both_subtitle_sources(self):
        await self.conversation.handle_client_json({"type": "start_of_speech"}, "")
        await self.conversation.handle_client_json({"type": "process_final", "nativeTranscript": "Austria"}, "")
        self.assertFalse(self.session.booking_slots["country_code"])

        socket = AsyncMock()
        socket.__aiter__.return_value = [
            json.dumps({"serverContent": {"inputTranscription": {"text": "Russia"}}}),
            json.dumps({"toolCall": {"functionCalls": [
                {"name": "set_patient_location", "id": "country", "args": {"country": "Austrelia"}},
            ]}}),
            json.dumps({"serverContent": {"turnComplete": True}}),
        ]
        await self.gemini.gemini_recv_loop(socket)

        self.assertEqual(self.session.booking_slots["country_code"], "AU")
        self.assertEqual(self.session.asking_for_field, "intl_postal")
        self.assertIn("4-digit postcode", socket.send.await_args_list[0].args[0])

    async def test_live_postal_and_phone_ignore_conflicting_subtitles(self):
        self.gemini.set_patient_location({"country": "Australia"})
        await self.conversation.handle_client_json({"type": "start_of_speech"}, "")
        with patch.object(countries, "lookup_postal_places", return_value=("Sydney",)) as lookup:
            await self.conversation.handle_client_json({"type": "process_final", "nativeTranscript": "3000"}, "")
            result = self.gemini.set_patient_location({"postal_code": "2000"})
        lookup.assert_called_once_with("2000", "AU")
        self.assertIn("Sydney", result["say_now"])

        await self.conversation.handle_client_json({"type": "start_of_speech"}, "")
        self.gemini.set_patient_location({"confirmation": "yes"})
        await self.conversation.handle_client_json({"type": "start_of_speech"}, "")
        await self.conversation.handle_client_json({"type": "process_final", "nativeTranscript": "0412345678"}, "")
        self.assertEqual(
            (await self.gemini.prepare_review_summary({"phone": "0412345"}))["status"], "ask_again",
        )
        self.assertFalse(self.session.booking_slots["phone"])

    async def test_philippines_voice_recovers_when_model_skips_city_confirmation(self):
        def tool(name, call_id, **args):
            return {"toolCall": {"functionCalls": [{"name": name, "id": call_id, "args": args}]}}

        def turn_complete(**content):
            return {"serverContent": {**content, "turnComplete": True}}

        socket = AsyncMock()
        self.session.gemini_ws = socket
        socket.__aiter__.return_value = [json.dumps(frame) for frame in (
            tool("set_patient_location", "country", country="Philippines"),
            turn_complete(outputTranscription={"text": "May I have your 4-digit postal code?"}),
            tool("set_patient_location", "unknown_zip", postal_code="2652"),
            turn_complete(outputTranscription={"text": "I could not find a city for 2652. Where do you live?"}),
            tool("set_patient_location", "corrected_zip", city="1000"),
            turn_complete(outputTranscription={"text": "Based"}),
            {"serverContent": {"inputTranscription": {"text": "no"}}},
            turn_complete(outputTranscription={"text": "Perfect! Could you please provide your mobile number?"}),
            tool("prepare_review_summary", "wrong_tool", phone="09171234567"),
            tool("set_patient_location", "correct_tool", confirmation="right"),
            tool("prepare_review_summary", "same_turn", phone="09171234567"),
            turn_complete(),
            tool("prepare_review_summary", "invalid_phone", phone="7123456789"),
            turn_complete(outputTranscription={"text": "Please repeat your Philippines mobile number."}),
            tool("prepare_review_summary", "valid_phone", phone="09171234567"),
            turn_complete(outputTranscription={"text": "Please say submit to send your appointment request, or cancel."}),
        )]

        with patch.object(countries, "lookup_postal_places", side_effect=[(), ("Manila",)]):
            await self.gemini.gemini_recv_loop(socket)

        messages = [json.loads(call.args[0]) for call in socket.send.await_args_list]
        results = {
            response["id"]: response["response"]["result"]
            for message in messages if "toolResponse" in message
            for response in message["toolResponse"]["functionResponses"]
        }
        self.assertTrue(any("The city is still pending" in msg.get("realtimeInput", {}).get("text", "")
                            for msg in messages))
        self.assertEqual(results["unknown_zip"]["status"], "postal_not_found")
        self.assertEqual(results["corrected_zip"]["status"], "confirm_city")
        expected_caption = results["corrected_zip"]["say_now"]
        self.assertIn(("model", expected_caption), self.session.transcript_history)
        self.assertTrue(any(
            call.args[0].get("type") == "reply_complete" and call.args[0].get("botText") == expected_caption
            for call in self.send.await_args_list
        ))
        self.assertEqual(results["wrong_tool"]["next_tool"], "set_patient_location")
        self.assertNotIn("say_now", results["wrong_tool"])
        self.assertEqual(results["correct_tool"]["city"], "Manila")
        self.assertEqual(results["same_turn"]["missing"], "phone")
        self.assertEqual(results["invalid_phone"]["missing"], "phone")
        self.assertEqual(results["valid_phone"]["status"], "ok")
        self.assertEqual(self.session.booking_slots["city"], "Manila")
        self.assertEqual(self.session.booking_slots["pincode"], "1000")
        self.assertEqual(self.session.booking_slots["phone"], "+639171234567")

    def test_india_uses_the_existing_pincode_step(self):
        self.assertEqual(self.gemini.set_patient_location({"country": "India"})["status"], "india")
        self.assertEqual(self.session.asking_for_field, "pincode")
        self.assertEqual(self.session.booking_slots["country_code"], "IN")

    async def test_unknown_postal_is_not_saved_and_can_be_retried(self):
        self.assertIn("5-digit postal code", await self.chat("Thailand"))
        with patch.object(countries, "lookup_postal_places", side_effect=[(), ("Bangkok",)]):
            self.assertIn("could not find a city", await self.chat("10110"))
            self.assertFalse(self.session.booking_slots["pincode"])
            self.assertIn("Bangkok", await self.chat("10110"))

    async def test_country_is_required_before_any_postal_lookup(self):
        with patch.object(countries, "lookup_postal_places") as lookup:
            self.assertIn("country", (await self.chat("101000")).lower())
            self.assertEqual(self.session.asking_for_field, "country")
            self.assertFalse(self.session.booking_slots["pincode"])
        lookup.assert_not_called()

    async def test_voice_replaces_premature_pincode_reply_after_booking_offer(self):
        # This conversation was already in Gujarati before the interrupted offer.
        self.session.current_language = "gu-IN"
        self.session.asking_for_field = None
        self.session.consultation_agreed = False
        self.session.user_concern = ""
        socket = AsyncMock()
        raw_audio = base64.b64encode(bytes(9600)).decode()
        socket.__aiter__.return_value = [json.dumps(frame) for frame in (
            {"serverContent": {"outputTranscription": {"text": "શું હું કન્સલ્ટેશન અપૉઇન્ટમેન્ટ બુક કરવામાં મદદ કરું?"}}},
            {"serverContent": {"interrupted": True}},
            {"serverContent": {"inputTranscription": {"text": "ना करो ना।यहां करो करो करो"}}},
            {"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": raw_audio}}]}}},
            {"serverContent": {"outputTranscription": {"text": "તમારા વિસ્તારનો 6 અંકનો પિનકોડ જણાવશો?"}, "turnComplete": True}},
        )]
        await self.gemini.gemini_recv_loop(socket)
        sent = [call.args[0] for call in self.send.await_args_list]
        reply = next(event for event in sent if event["type"] == "reply_complete")
        self.assertEqual(reply["botText"], countries.intl_text("ask_country", "gu"))
        self.assertEqual(reply["resumeSpeech"], reply["botText"])
        self.assertFalse(any(event["type"] == "audio_chunk" for event in sent))
        self.assertEqual(self.session.asking_for_field, "country")
        self.assertEqual(self.gemini.set_patient_location({"country": "India"})["status"], "india")

    async def test_voice_dentist_tool_refuses_unconfirmed_country(self):
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"toolCall": {"functionCalls": [
            {"name": "find_nearest_dentists", "id": "premature", "args": {"pincode": "395001"}},
        ]}})]
        with patch("voice_agent.services.dentist_service.validate_pincode_online") as lookup:
            await self.gemini.gemini_recv_loop(socket)
        lookup.assert_not_called()
        response = json.loads(socket.send.await_args.args[0])
        result = response["toolResponse"]["functionResponses"][0]["response"]["result"]
        self.assertEqual(result["status"], "country_required")
        self.assertFalse(self.session.booking_slots["pincode"])

    async def test_direct_hindi_booking_only_shows_country_before_pincode(self):
        self.session.asking_for_field = None
        self.session.consultation_agreed = False
        self.session.consultation_offered = False
        self.session.current_language = "hi-IN"
        socket = AsyncMock()
        pcm = base64.b64encode(bytes(9600)).decode()
        socket.__aiter__.return_value = [json.dumps({"serverContent": frame}) for frame in (
            {"inputTranscription": {"text": "मुझे अपॉइंटमेंट बुक करनी है।"}},
            {"modelTurn": {"parts": [{"inlineData": {"data": pcm}}]}},
            {"outputTranscription": {"text": "आपके क्षेत्र का 6 अंकों का पिनकोड क्या है?"}, "turnComplete": True},
        )]
        await self.gemini.gemini_recv_loop(socket)
        events = [call.args[0] for call in self.send.await_args_list]
        self.assertFalse(any(event["type"] in ("bot_text_chunk", "audio_chunk") for event in events))
        replies = [event for event in events if event["type"] == "reply_complete"]
        self.assertEqual([event["botText"] for event in replies], [countries.intl_text("ask_country", "hi")])
        self.assertTrue(next(event for event in events if event["type"] == "bot_spoken_text")["replaceProvisional"])

    def test_voice_country_question_waits_for_a_new_turn(self):
        self.assertEqual(self.gemini.set_patient_location({"ask_country": True})["status"], "country_required")
        self.assertEqual(self.gemini.set_patient_location({"country": "India"})["status"], "country_required")
        self.session.current_voice_turn_id += 1
        self.assertEqual(self.gemini.set_patient_location({"country": "India"})["status"], "india")

    async def test_voice_decline_releases_hold_before_turn_complete(self):
        self.session.consultation_offered = True
        self.session.consultation_agreed = False
        self.session.asking_for_field = None
        socket = AsyncMock()
        pcm = b"\x01\x02" * 450000

        async def frames():
            yield json.dumps({"serverContent": {"inputTranscription": {
                "text": "अरे, यार। मैं अपॉइंटमेंट बुक नहीं करा रही। आप कम कहो।",
            }}})
            yield json.dumps({"serverContent": {"modelTurn": {"parts": [
                {"inlineData": {"data": base64.b64encode(pcm).decode()}},
            ]}}})
            self.assertTrue(any(call.args[0]["type"] == "audio_chunk" for call in self.send.await_args_list))
            yield json.dumps({"serverContent": {"outputTranscription": {"text": "કોઈ વાંધો નહીં."}, "turnComplete": True}})

        socket.__aiter__.side_effect = frames
        await self.gemini.gemini_recv_loop(socket)
        chunks = [call.args[0] for call in self.send.await_args_list if call.args[0]["type"] == "audio_chunk"]
        self.assertTrue(all(len(json.dumps(chunk).encode()) < 1048576 for chunk in chunks))
        self.assertEqual(b"".join(base64.b64decode(chunk["audioBase64"])[44:] for chunk in chunks), pcm)
        self.assertFalse(self.session.consultation_offered)
        self.assertFalse(self.session.consultation_agreed)
        self.assertTrue(self.session.consultation_declined)
        self.assertFalse(self.gemini._hold_audio_until_country_check())

    async def test_voice_flushes_large_held_reply_as_bounded_audio_chunks(self):
        self.session.consultation_offered = True
        pcm = bytes(900000)
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps(frame) for frame in (
            {"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(pcm).decode()}}]}}},
            {"serverContent": {"outputTranscription": {"text": "Which country do you currently live in?"}, "turnComplete": True}},
        )]
        await self.gemini.gemini_recv_loop(socket)
        chunks = [call.args[0] for call in self.send.await_args_list if call.args[0]["type"] == "audio_chunk"]
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(json.dumps(chunk).encode()) < 1048576 for chunk in chunks))
        self.assertEqual(sum(len(base64.b64decode(chunk["audioBase64"])) - 44 for chunk in chunks), len(pcm))

    def test_declined_booking_reopens_only_on_explicit_request(self):
        self.session.consultation_offered = True
        self.session.consultation_agreed = False
        self.conversation.update_session_memory("I don't want to book an appointment.")
        self.conversation.update_session_memory("Yes, tell me about the consultation process.")
        self.assertTrue(self.session.consultation_declined)
        self.assertEqual(self.gemini.set_patient_location({"ask_country": True})["status"], "booking_declined")
        self.conversation.update_session_memory("I would like to book an appointment now.")
        self.assertFalse(self.session.consultation_declined)
        self.assertEqual(self.session.asking_for_field, "country")

    def test_live_audio_can_decline_and_reopen_without_captions(self):
        self.session.consultation_offered = True
        self.assertEqual(self.gemini.set_patient_location({"decline_booking": True})["status"], "booking_declined")
        self.assertFalse(self.session.current_user_transcription)
        self.assertFalse(self.gemini._hold_audio_until_country_check())
        self.assertEqual(self.gemini.set_patient_location({"ask_country": True})["status"], "booking_declined")
        result = self.gemini.set_patient_location({"ask_country": True, "reopen_requested": True})
        self.assertEqual(result["status"], "country_required")
        self.assertFalse(self.session.consultation_declined)
        self.assertEqual(self.session.asking_for_field, "country")


class BookingResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session()
        self.send = AsyncMock()
        self.gemini = GeminiClient(self.session, self.send, AsyncMock())
        self.conversation = ConversationManager(self.session, self.send, self.gemini)
        self.gemini.conversation_manager = self.conversation

    async def test_legacy_reconnect_uses_saved_step_without_travel_lookup(self):
        self.session.is_travel_booking_turn = True
        self.session.travel_destination_city = "Nearest"
        old_prompt = "SYSTEM INSTRUCTION: The user has reconnected. Offer the nearest doctors."
        with patch("voice_agent.services.dentist_service.get_nearest_dentists_for_travel") as lookup:
            await self.conversation.handle_client_json({
                "type": "text_input", "text": old_prompt, "isVoiceMode": True,
                "slots": {
                    "first_name": "Test", "message": "Tooth pain", "country_code": "IN",
                    "city": "Surat", "pincode": "395001", "clinic_city": "Nearest",
                },
                "booking_resume": {"field": "phone"},
            }, "")
            lookup.assert_not_called()
        reply = self.send.await_args.args[0]
        self.assertIn("continue your booking", reply["botText"])
        self.assertIn("mobile phone number", reply["botText"])
        self.assertNotIn("Nearest", reply["botText"])
        self.assertEqual(reply["slots"]["city"], "Surat")
        self.assertFalse(self.session.is_travel_booking_turn)
        self.assertEqual(self.session.asking_for_field, "phone")

    async def test_reconnect_restores_pending_postal_confirmation(self):
        await self.conversation.handle_client_json({
            "type": "resume_booking",
            "slots": {"first_name": "Test", "message": "Tooth pain", "country_code": "PH", "pincode": "1000"},
            "booking_resume": {"field": "intl_city_confirm", "pending_intl_city": "Manila"},
        }, "")
        self.assertIn("Manila", self.send.await_args.args[0]["botText"])
        self.assertFalse(self.session.booking_slots["city"])
        self.session.current_voice_turn_id += 1
        confirmed = self.gemini.set_patient_location({"confirmation": "right"})
        self.assertEqual(confirmed["city"], "Manila")
        self.assertEqual(self.session.asking_for_field, "phone")

    async def test_reconnect_restores_shared_postcode_without_picking_a_town(self):
        with patch.object(countries, "lookup_postal_places", return_value=("Kroppen", "Ruhland")):
            await self.conversation.handle_client_json({
                "type": "resume_booking",
                "slots": {"first_name": "Test", "message": "Tooth pain", "country_code": "DE", "pincode": "01945"},
                "booking_resume": {"field": "intl_city"},
            }, "")
        self.assertIn("Kroppen, Ruhland", self.send.await_args.args[0]["botText"])
        self.assertEqual(self.session.booking_slots["pincode"], "01945")
        self.assertFalse(self.session.booking_slots["city"])

    async def test_reconnect_restores_updated_indian_city_question(self):
        await self.conversation.handle_client_json({
            "type": "resume_booking",
            "slots": {
                "first_name": "Test", "message": "Tooth pain",
                "country_code": "IN", "pincode": "781001", "city": "Guwahati",
            },
            "booking_resume": {"field": "city_confirmation", "pending_pincode": "395001", "pending_city": "Surat"},
        }, "")
        reply = self.send.await_args.args[0]
        self.assertIn("395001", reply["botText"])
        self.assertIn("Surat", reply["botText"])
        self.assertNotIn("Guwahati", reply["botText"])
        self.assertEqual(self.session.asking_for_field, "city_confirmation")

    async def test_reconnect_restores_review_without_submitting(self):
        await self.conversation.handle_client_json({
            "type": "resume_booking",
            "slots": {"first_name": "Test", "message": "Tooth pain", "country_code": "CH",
                      "city": "Zurich", "pincode": "8000", "phone": "+41791234567"},
        }, "")
        reply = self.send.await_args.args[0]
        self.assertIn("Zurich", reply["botText"])
        self.assertIn("submit", reply["botText"])
        self.assertIn("submit", reply["resumeSpeech"])
        self.assertNotIn("+41791234567", reply["resumeSpeech"])
        # Played as two clips: the pre-generated welcome line first, then the question
        from voice_agent.ai.conversation_manager import resume_welcome_texts
        welcome, question = reply["resumeSpeechParts"]
        self.assertIn(welcome, resume_welcome_texts())
        self.assertEqual(f"{welcome} {question}", reply["resumeSpeech"])
        self.assertEqual(self.session.last_review_summary_slots["city"], "Zurich")
        self.assertFalse(self.session.booking_slots["is_submitted"])

    def test_travel_needs_a_destination(self):
        self.assertIsNone(extract_travel_destination_request("The nearest doctors, please"))
        self.assertEqual(extract_travel_destination_request("Find dentists in Surat"), "Surat")
        with patch("voice_agent.services.dentist_service.get_nearest_dentists_for_travel") as lookup:
            self.assertEqual(self.gemini.find_dentists_in_city({"city": "Nearest"})["status"], "no_destination")
            lookup.assert_not_called()


class ReplyLanguageTests(unittest.TestCase):
    def setUp(self):
        self.session = Session()
        self.gemini = GeminiClient(self.session, AsyncMock(), AsyncMock())

    def switch(self, code, phrase, cue):
        return self.gemini.set_reply_language({"language": code, "spoken_phrase": phrase, "language_cue": cue})

    def test_gujarati_call_is_not_switched_to_hindi_by_a_mixed_phrase(self):
        self.assertEqual(self.switch("gu", "मारू नाम निखिल छे", "मारू नाम")["reply_language"], "gu-IN")
        result = self.switch("hi", "एक काम करो ना, पिन कोड ऐड करती हूं मारो 6011", "एक काम करो ना")
        self.assertEqual(result["reply_language"], "gu-IN")

    def test_gujarati_call_switches_to_hindi_for_a_plain_hindi_phrase_or_request(self):
        self.switch("gu", "maru naam Nikhil chhe", "maru naam")
        self.assertEqual(self.switch("hi", "मुझे दांत में दर्द होता है", "मुझे दांत में दर्द")["reply_language"], "hi-IN")
        self.switch("gu", "maru naam Nikhil chhe", "maru naam")
        self.assertEqual(self.switch("hi", "hindi mein baat karo maro", "hindi")["reply_language"], "hi-IN")

    def test_hindi_call_switches_back_to_gujarati(self):
        self.switch("hi", "मेरा नाम निखिल है", "मेरा नाम")
        self.assertEqual(self.switch("gu", "हां, बराबर छे", "बराबर छे")["reply_language"], "gu-IN")

    def test_cue_quoted_in_another_script_still_switches(self):
        # 'mera naam' quoted for a Devanagari caption used to be rejected, keeping the call in English
        self.assertEqual(self.switch("hi", "मेरा नाम निखिल है", "mera naam")["reply_language"], "hi-IN")
        self.assertEqual(self.switch("gu", "મારું નામ નિખિલ છે", "maru naam")["reply_language"], "gu-IN")

    def test_cue_in_another_script_needs_a_real_sentence(self):
        self.session.user_name = "Nikhil"
        for phrase, cue in (("निखिल", "nikhil"), ("हां जी", "haan ji"), ("निखिल 395001", "mera")):
            with self.subTest(phrase=phrase):
                self.assertEqual(self.switch("hi", phrase, cue)["reply_language"], "en-IN")
        self.assertEqual(self.switch("hi", "Nikhil Kumar Joshi", "")["reply_language"], "en-IN")


class RememberedCountryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session()
        self.send = AsyncMock()
        self.gemini = GeminiClient(self.session, self.send, AsyncMock())
        self.conversation = ConversationManager(self.session, self.send, self.gemini)
        self.gemini.conversation_manager = self.conversation
        self.session.consultation_offered = True
        self.conversation._set_country("NZ")

    def test_country_memory_is_outside_the_crm_slots(self):
        self.assertEqual(self.session.remembered_country_code, "NZ")
        self.assertNotIn("remembered_country_code", self.session.booking_slots)
        self.assertIn("New Zealand", self.gemini._remembered_country_rule())

    def test_postal_code_after_a_decline_continues_in_the_remembered_country(self):
        self.assertEqual(self.gemini.set_patient_location({"decline_booking": True})["status"], "booking_declined")
        self.session.current_voice_turn_id += 1
        with patch.object(countries, "lookup_postal_places", return_value=("Mount Victoria",)) as lookup:
            result = self.gemini.set_patient_location({"postal_code": "6011"})
        lookup.assert_called_once_with("6011", "NZ")
        self.assertFalse(self.session.consultation_declined)
        self.assertIn("Mount Victoria", result["say_now"])

    async def test_dentist_tool_never_treats_a_foreign_postcode_as_indian_after_a_decline(self):
        self.gemini.set_patient_location({"decline_booking": True})
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"toolCall": {"functionCalls": [
            {"name": "find_nearest_dentists", "id": "pin", "args": {"pincode": "6011"}},
        ]}})]
        with patch("voice_agent.services.dentist_service.get_nearest_dentists") as lookup:
            await self.gemini.gemini_recv_loop(socket)
        lookup.assert_not_called()
        result = json.loads(socket.send.await_args.args[0])["toolResponse"]["functionResponses"][0]["response"]["result"]
        self.assertEqual(result["status"], "not_applicable")
        self.assertIn("New Zealand", result["message"])

    async def test_reconnect_without_country_in_the_snapshot_keeps_the_remembered_country(self):
        self.session.booking_slots["country_code"] = ""
        self.session.booking_slots["country"] = ""
        await self.conversation.resume_booking({"slots": {}})
        self.assertEqual(self.session.booking_slots["country_code"], "NZ")


class ReopenWithChatBubblesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session()
        self.send = AsyncMock()
        self.gemini = GeminiClient(self.session, self.send, AsyncMock())
        self.conversation = ConversationManager(self.session, self.send, self.gemini)
        self.gemini.conversation_manager = self.conversation

    def bubbles(self, *pairs):
        return [{"role": role, "parts": [{"text": text}]} for role, text in pairs]

    async def test_reopen_takes_name_from_the_bubbles_instead_of_asking_again(self):
        history = self.bubbles(
            ("model", "Namaste! I am Riya, your USD Consultant. What is your name?"),
            ("user", "Mera naam Nikhil hai"),
            ("model", "Namaste Nikhil! What dental concern do you have?"),
            ("user", "Daant mein dard"),
            ("model", "Would you like me to help book a consultation?"),
        )
        await self.conversation.resume_booking({"slots": {}, "history": history, "booking_resume": {}})
        self.assertIn("Patient: Mera naam Nikhil hai", self.session.resume_recap)
        self.assertNotEqual(self.session.asking_for_field, "name")
        reply = self.send.await_args.args[0]["botText"]
        self.assertNotIn("name", reply.lower())

    async def test_reopen_mid_booking_continues_at_the_phone_step(self):
        self.conversation._set_country("GR")
        self.session.booking_slots.update({"pincode": "104 31", "city": "Athens"})
        history = self.bubbles(("user", "Nikhil"), ("model", "Namaste Nikhil!"), ("user", "Daant mein dard"))
        await self.conversation.resume_booking({"slots": dict(self.session.booking_slots), "history": history,
                                                "booking_resume": {"consultation_agreed": True}})
        self.assertEqual(self.session.asking_for_field, "phone")

    def test_recap_keeps_only_the_start_and_end_of_a_long_chat(self):
        from voice_agent.ai.conversation_manager import build_resume_recap
        history = self.bubbles(*[("user" if i % 2 else "model", f"turn {i} " + "x" * 400) for i in range(20)])
        recap = build_resume_recap(history)
        self.assertEqual(len(recap.splitlines()), 11)
        self.assertIn("turn 0", recap)
        self.assertIn("turn 5", recap)
        self.assertIn("turn 19", recap)
        self.assertLess(len(recap), 2700)

    async def test_reopen_after_a_long_chat_still_knows_the_name_from_the_start(self):
        # The browser sends the first bubbles + the last ones; the recap Riya gets must keep the name exchange
        history = self.bubbles(("model", "Namaste! What is your name?"), ("user", "¿Adónde quieres ir?"),
                               ("model", "Sorry, could you say it again?"), ("user", "mein naam Mehak hai"),
                               ("model", "नमस्ते महक! आपको क्या समस्या है?"),
                               *[("user" if i % 2 else "model", f"later turn {i}") for i in range(20)])
        await self.conversation.resume_booking({"slots": {}, "history": history, "booking_resume": {}})
        self.assertIn("महक", self.session.resume_recap)


class LiveContextTrimTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session()
        self.gemini = GeminiClient(self.session, AsyncMock(), AsyncMock())
        for role, text in [("model", "What is your name?"), ("user", "Mera naam Nikhil hai"),
                           ("model", "Namaste Nikhil! What is your dental concern?"), ("user", "Daant mein dard")]:
            self.session.add_transcript_turn(role, text)

    async def test_memory_note_is_resent_near_the_trim_point_with_the_call_start(self):
        self.session.gemini_ws = AsyncMock()
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"usageMetadata": {"promptTokenCount": int(LIVE_CONTEXT_TRIGGER_TOKENS * 0.98)}})]
        await self.gemini.sync_slots_to_gemini()
        self.session.gemini_ws.send.reset_mock()
        await self.gemini.gemini_recv_loop(socket)
        note = json.loads(self.session.gemini_ws.send.await_args.args[0])["clientContent"]["turns"][0]["parts"][0]["text"]
        # Riya's own words carry the name (she heard the audio); the patient's speech-to-text captions are left out
        self.assertIn("Riya: Namaste Nikhil! What is your dental concern?", note)
        self.assertNotIn("Mera naam Nikhil hai", note)
        self.assertNotIn("Daant mein dard", note)

    async def test_turn_with_a_tool_sends_no_note(self):
        # the tool's own response already told Riya what changed; a note copy would only grow the billed context
        self.session.gemini_ws = AsyncMock()
        await self.gemini.sync_slots_to_gemini()
        self.session.gemini_ws.send.reset_mock()
        self.session.booking_slots["pincode"] = "395007"
        self.session.note_turn_had_tool = True
        await self.gemini.sync_slots_to_gemini()
        self.session.gemini_ws.send.assert_not_called()
        # nothing changed since: the next plain turn sends nothing either
        await self.gemini.sync_slots_to_gemini()
        self.session.gemini_ws.send.assert_not_called()

    async def test_fact_changed_without_a_tool_sends_the_full_note_once(self):
        self.session.gemini_ws = AsyncMock()
        await self.gemini.sync_slots_to_gemini()
        self.session.gemini_ws.send.reset_mock()
        self.session.booking_slots["is_submitted"] = True
        await self.gemini.sync_slots_to_gemini()
        await self.gemini.sync_slots_to_gemini()
        self.assertEqual(self.session.gemini_ws.send.await_count, 1)
        note = json.loads(self.session.gemini_ws.send.await_args.args[0])["clientContent"]["turns"][0]["parts"][0]["text"]
        self.assertIn("Submitted: yes", note)

    async def test_no_resend_far_below_the_trim_point(self):
        self.session.gemini_ws = AsyncMock()
        await self.gemini.sync_slots_to_gemini()
        self.session.gemini_ws.send.reset_mock()
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"usageMetadata": {"promptTokenCount": int(LIVE_CONTEXT_TRIGGER_TOKENS * 0.6)}})]
        await self.gemini.gemini_recv_loop(socket)
        self.session.gemini_ws.send.assert_not_called()

    async def test_tool_call_turn_counts_half_the_summed_prompt(self):
        # summed over the tool-call round and the reply = half the real context: far from the trim point
        self.session.gemini_ws = AsyncMock()
        await self.gemini.sync_slots_to_gemini()
        self.session.gemini_ws.send.reset_mock()
        self.session.live_tool_rounds = 1
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"usageMetadata": {"promptTokenCount": int(LIVE_CONTEXT_TRIGGER_TOKENS * 0.98)}})]
        await self.gemini.gemini_recv_loop(socket)
        self.session.gemini_ws.send.assert_not_called()
        self.assertEqual(self.session.live_tool_rounds, 0)

    async def test_memory_note_resent_only_once_until_the_trim_runs(self):
        self.session.gemini_ws = AsyncMock()
        await self.gemini.sync_slots_to_gemini()
        self.session.gemini_ws.send.reset_mock()
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"usageMetadata": {"promptTokenCount": n}})
                                         for n in (int(LIVE_CONTEXT_TRIGGER_TOKENS * f) for f in (0.88, 0.92, 0.96))]
        await self.gemini.gemini_recv_loop(socket)
        self.assertEqual(self.session.gemini_ws.send.await_count, 1)
        # the trim shrank the context; the next approach to the trim point re-sends once more
        self.session.gemini_ws.send.reset_mock()
        socket.__aiter__.return_value = [json.dumps({"usageMetadata": {"promptTokenCount": n}})
                                         for n in (int(LIVE_CONTEXT_TRIGGER_TOKENS * f) for f in (0.72, 0.88, 0.9))]
        await self.gemini.gemini_recv_loop(socket)
        self.assertEqual(self.session.gemini_ws.send.await_count, 1)



class ReplyLanguageTrackingTests(unittest.TestCase):
    """Riya follows the patient's language natively; the backend follows the language of her reply."""
    def setUp(self):
        self.session = Session()
        self.gemini = GeminiClient(self.session, AsyncMock(), AsyncMock())

    def test_language_follows_the_script_of_riyas_reply(self):
        for reply, expected in (
            ("[gu-IN] નમસ્તે નિખિલ! તમારા દાંત કે સ્માઇલ વિશે તમને શું સમસ્યા છે?", "gu-IN"),
            ("मैं समझ सकती हूँ, निखिल। क्या मैं आपकी कंसल्टेशन अपॉइंटमेंट बुक करने में मदद करूँ?", "hi-IN"),
            ("Sure! An Authorised Smile Designer is a dentist who completed the USD training. Would you like to know more?", "en-IN"),
            ("नमस्कार! तुम्ही कोणत्या शहरात राहता? मला तुमचा पिनकोड सांगा, आहे ना?", "mr-IN"),
        ):
            with self.subTest(expected=expected):
                self.gemini._track_reply_language(reply, "can you tell me about it")
                self.assertEqual(self.session.current_language, expected)

    def test_short_or_mixed_replies_keep_the_language(self):
        self.session.current_language = "gu-IN"
        for reply in ("Dr. Jay Patel", "OK", "સરસ! Dr. Jay Patel, Ultimate Smile Design, Laboratory, Appointment"):
            with self.subTest(reply=reply):
                self.gemini._track_reply_language(reply, "can you tell me about it")
                self.assertEqual(self.session.current_language, "gu-IN")

    def test_name_or_acknowledgement_alone_never_changes_the_language(self):
        self.session.user_name = "Nikhil"
        for patient in ("निखिल", "haan ji", "Nikhil 395001", ""):
            with self.subTest(patient=patient):
                self.gemini._track_reply_language("मैं समझ सकती हूँ, निखिल। क्या मैं आपकी मदद करूँ?", patient)
                self.assertEqual(self.session.current_language, "en-IN")


class PatientLanguageTrackingTests(unittest.TestCase):
    """A call is never stuck in its first switch: the patient's own sentence moves the language back and forth."""
    def setUp(self):
        self.session = Session()
        self.session.user_name = "Nikhil"
        self.gemini = GeminiClient(self.session, AsyncMock(), AsyncMock())

    def test_plain_hindi_unlocks_a_gujarati_call(self):
        # Real captions from a call that stayed in Gujarati for good
        for patient in ("मैं अभी भारत में रहता हूं।", "एक काम करो ना, मेरे को अपॉइंटमेंट बुक कराओ।",
                        "मैं व्यवसाय और प्रोफेशन से एक एआई इंजीनियर हूं।", "अल्टीमेट स्माइल डिजाइन है क्या?"):
            with self.subTest(patient=patient):
                self.session.current_language = "gu-IN"
                self.gemini._track_patient_language(patient)
                self.assertEqual(self.session.current_language, "hi-IN")

    def test_switches_back_and_forth_as_often_as_the_patient(self):
        self.session.current_language = "en-IN"
        for patient, expected in (
            ("मुझे दांतों में दर्द है", "hi-IN"),
            ("મને દાંતમાં દુખાવો થઈ રહ્યો છે", "gu-IN"),
            ("मैं अभी भारत में रहता हूं", "hi-IN"),
            ("Can you tell me what is the difference between your smile designer and my dentist?", "en-IN"),
            ("मेरा पिनकोड क्या है वो मुझे नहीं पता", "hi-IN"),
        ):
            with self.subTest(patient=patient):
                self.gemini._track_patient_language(patient)
                self.assertEqual(self.session.current_language, expected)

    def test_gujarati_captioned_in_devanagari_stays_gujarati(self):
        for patient in ("मारे अपॉइंटमेंट बुक करवी छे", "नरेश नहीं हरेश", "हां, बराबर छे", "सुरतमां रहुं छुं"):
            with self.subTest(patient=patient):
                self.session.current_language = "gu-IN"
                self.gemini._track_patient_language(patient)
                self.assertEqual(self.session.current_language, "gu-IN")

    def test_names_numbers_acknowledgements_and_mixed_words_keep_the_language(self):
        for patient in ("निखिल", "Nikhil", "394130", "Yes. 7984265299", "haan ji", "OK", "Dr. Janu Shah",
                        "smile design veneers", "क्या?"):
            with self.subTest(patient=patient):
                self.session.current_language = "gu-IN"
                self.gemini._track_patient_language(patient)
                self.assertEqual(self.session.current_language, "gu-IN")


class FastLookupTests(unittest.TestCase):
    """lookup_knowledge returns only the matching intents, word-for-word, from RAM."""
    def setUp(self):
        patcher = patch("voice_agent.services.redis_service.lookup_knowledge_topic_from_redis", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        from voice_agent.retrieval import knowledge_loader as kl
        self.kl = kl

    def test_every_intent_comes_back_word_for_word_and_small(self):
        import re as _re
        for topic, name, block, _q, _k in self.kl._intent_entries():
            if name == "profession_smile_connection":
                continue
            with self.subTest(intent=name):
                result = self.kl.lookup_knowledge(intents=[name], question="")
                self.assertEqual(result["status"], "ok")
                text = "\n".join(result["knowledge"].values())
                self.assertLess(len(text), 9500)
                self.assertNotIn("\nkeywords:", "\n" + text)
                # the reply script itself is untouched
                for line in block.split("\n"):
                    if line.strip() and not line.startswith(("-", " ", "#")) and ":" not in line and len(line) > 30:
                        self.assertIn(line.rstrip(), text)

    def test_the_question_alone_finds_the_right_intent(self):
        entries = self.kl._intent_entries()
        questions = [(name, q) for _t, name, _b, qs, _k in entries for q in qs]
        found = sum(1 for name, q in questions if name in [e[1] for e in self.kl._search_intents(q)])
        self.assertGreaterEqual(found / len(questions), 0.95)

    def test_profession_returns_only_that_profession(self):
        text = "\n".join(self.kl.lookup_knowledge(intents=["profession_smile_connection"],
                                                  question="patient is an AI engineer")["knowledge"].values())
        self.assertIn("profession: Engineer", text)
        self.assertIn("master_rules:", text)
        self.assertNotIn("Receptionist", text)
        other = "\n".join(self.kl.lookup_knowledge(intents=["profession_smile_connection"],
                                                   question="patient is a farmer")["knowledge"].values())
        self.assertIn("- Receptionist:", other)
        self.assertLess(len(other), 4000)

    def test_unknown_intent_falls_back_to_the_question_then_the_topic(self):
        result = self.kl.lookup_knowledge(topics=["pricing"], intents=["no_such_intent"], question="")
        self.assertIn("pricing", result["knowledge"])
        self.assertEqual(self.kl.lookup_knowledge(topics=["nothing"])["status"], "unavailable")


class InlineKnowledgeTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("voice_agent.services.redis_service.lookup_knowledge_topic_from_redis", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_live_prompt_carries_the_compact_knowledge_base(self):
        from voice_agent.ai.prompt_builder import get_system_prompt
        from voice_agent.retrieval.knowledge_loader import LIVE_INLINE_KNOWLEDGE, list_knowledge_topics
        if not LIVE_INLINE_KNOWLEDGE:
            self.skipTest("GEMINI_LIVE_INLINE_KNOWLEDGE is off")
        with patch("voice_agent.services.redis_service.get_cached_prompts_from_redis", return_value=None):
            prompt = get_system_prompt(force_reload=True, live=True)
        for topic in list_knowledge_topics():
            self.assertIn(f"### {topic}\n", prompt)
        self.assertIn("Think of it like comparing a Maruti and a Mercedes.", prompt)
        self.assertNotIn("\nkeywords:", prompt)
        self.assertNotIn("call lookup_knowledge", prompt)


class LiveToolDeclarationAndCostTests(unittest.TestCase):
    def test_live_tool_declarations_have_blocking_only_on_live_copy(self):
        from voice_agent.gemini.client import (
            APPOINTMENT_TOOL_DECLARATION, LOOKUP_KNOWLEDGE_TOOL, VOICE_LANGUAGE_TOOL, _live_tool_declarations,
        )
        with patch.dict("os.environ", {"GEMINI_LIVE_BLOCKING_TOOLS": "1", "GEMINI_LIVE_COMPACT_PROMPT": "1"}):
            live_decls = _live_tool_declarations(include_knowledge=True)
        self.assertEqual(len(live_decls), 8)
        for decl in live_decls:
            self.assertEqual(decl.get("behavior"), "BLOCKING")
        for chat_decl in APPOINTMENT_TOOL_DECLARATION["functionDeclarations"]:
            self.assertNotIn("behavior", chat_decl)
        self.assertNotIn("behavior", VOICE_LANGUAGE_TOOL)
        self.assertNotIn("behavior", LOOKUP_KNOWLEDGE_TOOL)

        with patch.dict("os.environ", {"GEMINI_LIVE_BLOCKING_TOOLS": "0"}):
            non_blocking_decls = _live_tool_declarations(include_knowledge=True)
        for decl in non_blocking_decls:
            self.assertNotIn("behavior", decl)

    def test_compact_live_prompt_trims_chat_only_rules_and_keeps_chat_unchanged(self):
        from voice_agent.ai import prompt_builder as pb
        with patch("voice_agent.services.redis_service.get_cached_prompts_from_redis", return_value=None):
            with patch.dict("os.environ", {"GEMINI_LIVE_COMPACT_PROMPT": "0"}):
                live_full = pb.get_system_prompt(force_reload=True, live=True)
                chat_full = pb.get_system_prompt(force_reload=True, live=False)
            with patch.dict("os.environ", {"GEMINI_LIVE_COMPACT_PROMPT": "1"}):
                live_compact = pb.get_system_prompt(force_reload=True, live=True)
                chat_compact = pb.get_system_prompt(force_reload=True, live=False)

        self.assertEqual(chat_full, chat_compact)
        self.assertLess(len(live_compact), len(live_full))
        for kept in (
            "DOCTOR AS A PATIENT PROFESSION",
            "1 lakh smiles",
            "Master Ceramist, Haresh Savani",
            "Achernar",
            "Step 3.0. Country FIRST",
            "Step 6. Review summary",
        ):
            self.assertIn(kept, live_compact)
        for stripped in (
            "29. HTML COMMENT COMMANDS",
            "<!-- [LINK_CONSULT] -->",
            "TYPO TOLERANCE (text mode)",
            "RE-RECITAL ON EVERY COMPLETE UPDATE",
        ):
            self.assertNotIn(stripped, live_compact)

    def test_calculate_live_usage_cost_includes_thoughts_and_formats_inr(self):
        from voice_agent.gemini.client import calculate_live_usage_cost, format_live_usage_cost
        totals = {
            "in_text": 20000,
            "in_audio": 1500,
            "out_text": 400,
            "thoughtsTokenCount": 600,
            "out_audio": 3000,
        }
        with patch.dict("os.environ", {"USD_INR_RATE": "92.9"}):
            cost = calculate_live_usage_cost(totals)
            line = format_live_usage_cost(totals)
        self.assertAlmostEqual(cost["in_text_usd"], 0.015, places=9)
        self.assertAlmostEqual(cost["in_audio_usd"], 0.0045, places=9)
        self.assertAlmostEqual(cost["out_text_thoughts_usd"], 0.0045, places=9)
        self.assertAlmostEqual(cost["out_audio_usd"], 0.036, places=9)
        self.assertAlmostEqual(cost["total_usd"], 0.06, places=9)
        self.assertAlmostEqual(cost["total_inr"], 5.574, places=9)
        self.assertIn("[USAGE] COST", line)
        self.assertIn("out_text+thoughts=400+600", line)
        self.assertIn("INR 5.5740 @ 92.90", line)


class LiveToolCancellationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session()
        self.session.consultation_agreed = True
        self.session.asking_for_field = "country"
        self.send = AsyncMock()
        self.gemini = GeminiClient(self.session, self.send, AsyncMock())
        self.conversation = ConversationManager(self.session, self.send, self.gemini)
        self.gemini.conversation_manager = self.conversation

    async def test_tool_call_cancellation_skips_cancelled_calls_and_resets_tool_rounds(self):
        socket = AsyncMock()
        self.session.gemini_ws = socket
        socket.__aiter__.return_value = [json.dumps(frame) for frame in (
            {"toolCallCancellation": {"ids": ["cancelled_1"]}},
            {"toolCall": {"functionCalls": [
                {"name": "set_patient_location", "id": "cancelled_1", "args": {"country": "Australia"}},
                {"name": "set_patient_location", "id": "active_2", "args": {"country": "Brazil"}},
            ]}},
            {"toolCallCancellation": {"ids": ["active_2"]}},
            {"usageMetadata": {
                "promptTokenCount": int(LIVE_CONTEXT_TRIGGER_TOKENS * 0.90),
                "responseTokenCount": 40,
                "thoughtsTokenCount": 20,
            }},
        )]
        await self.gemini.gemini_recv_loop(socket)

        responses = [
            item["id"]
            for call in socket.send.await_args_list
            for item in json.loads(call.args[0]).get("toolResponse", {}).get("functionResponses", [])
        ]
        self.assertEqual(responses, ["active_2"])
        self.assertEqual(self.session.booking_slots["country_code"], "BR")
        self.assertEqual(self.session.live_tool_rounds, 0)
        self.assertEqual(self.session.live_usage_totals["thoughtsTokenCount"], 20)
        self.assertTrue(self.session.trim_note_resent)
        self.assertTrue(any(
            "[STATE UPDATE - do not read aloud]" in json.loads(call.args[0]).get("clientContent", {}).get("turns", [{}])[0].get("parts", [{}])[0].get("text", "")
            for call in socket.send.await_args_list
        ))


class FrontendSlotSyncAndProfessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session()
        self.send = AsyncMock()
        self.gemini = GeminiClient(self.session, self.send, AsyncMock())
        self.conversation = ConversationManager(self.session, self.send, self.gemini)
        self.gemini.conversation_manager = self.conversation

    async def test_sync_frontend_slots_and_restore_slots_preserve_all_fields_across_asr_and_sync(self):
        self.session.gemini_ws = AsyncMock()
        await self.conversation.handle_client_json({
            "type": "sync_frontend_slots",
            "isVoiceMode": True,
            "slots": {
                "first_name": "Nikhil",
                "last_name": "Joshi",
                "name": "Nikhil Joshi",
                "message": "Gap between front teeth",
                "profession": "AI Engineer",
                "country": "India",
                "country_code": "IN",
                "city": "Surat",
                "pincode": "395001",
                "doctor_name": "Dr. Jay Patel",
                "phone": "7984265299",
            },
        }, "")

        self.assertEqual(self.session.user_name, "Nikhil Joshi")
        self.assertEqual(self.session.user_profession, "AI Engineer")
        self.assertEqual(self.session.user_concern, "Gap between front teeth")
        self.assertEqual(self.session.booking_slots["country_code"], "IN")
        self.assertEqual(self.session.booking_slots["city"], "Surat")
        self.assertEqual(self.session.booking_slots["pincode"], "395001")
        self.assertEqual(self.session.booking_slots["doctor_name"], "Dr. Jay Patel")
        self.assertEqual(self.session.booking_slots["phone"], "7984265299")
        self.assertNotIn("profession", self.session.booking_slots)
        self.assertEqual(self.session.get_frontend_slots()["profession"], "AI Engineer")
        self.assertEqual(self.session.booking_resume_context()["profession"], "AI Engineer")

        # Noisy Voice ASR must not overwrite captured name, concern, or profession
        self.conversation.update_session_memory("i am going to market dant ok", [], voice_transcript_turn=2)
        self.assertEqual(self.session.user_name, "Nikhil Joshi")
        self.assertEqual(self.session.user_concern, "Gap between front teeth")
        self.assertEqual(self.session.user_profession, "AI Engineer")

        # restore_slots updates profession cleanly and syncs compact state to Gemini
        self.session.gemini_ws.send.reset_mock()
        await self.conversation.handle_client_json({
            "type": "restore_slots",
            "isVoiceMode": True,
            "userProfession": "Architect",
            "slots": {"profession": "Architect"},
        }, "")
        self.assertEqual(self.session.user_profession, "Architect")
        sent_note = json.loads(self.session.gemini_ws.send.await_args.args[0])["clientContent"]["turns"][0]["parts"][0]["text"]
        self.assertTrue(sent_note.startswith("[STATE UPDATE - do not read aloud]"))
        self.assertNotIn("[BACKEND NOTE", sent_note)
        for expected in ("Nikhil Joshi", "Architect", "India", "Surat", "395001", "Dr. Jay Patel", "Gap between front teeth", "7984265299"):
            self.assertIn(expected, sent_note)

    async def test_prepare_review_summary_emits_structured_slots_with_profession(self):
        self.session.user_name = "Nikhil Joshi"
        self.session.user_concern = "Tooth gap"
        self.session.user_profession = "Doctor"
        self.session.current_user_transcription = "7984265299"
        self.session.booking_slots.update(
            first_name="Nikhil",
            last_name="Joshi",
            country="India",
            country_code="IN",
            city="Surat",
            pincode="395001",
            doctor_name="Dr. Jay Patel",
            phone="7984265299",
            message="Tooth gap",
        )
        res = await self.gemini.prepare_review_summary({"phone": "7984265299", "doctor_name": "Dr. Jay Patel"})
        self.assertEqual(res["status"], "ok")
        card = next(c.args[0] for c in self.send.await_args_list if c.args[0].get("type") == "review_summary_card")
        self.assertEqual(card["userProfession"], "Doctor")
        self.assertEqual(card["slots"]["profession"], "Doctor")
        self.assertEqual(card["slots"]["city"], "Surat")
        self.assertEqual(card["slots"]["pincode"], "395001")
        self.assertEqual(card["slots"]["doctor_name"], "Dr. Jay Patel")

    async def test_booking_is_saved_only_by_the_api_and_edit_cancel_rebook_use_its_lead_id(self):
        from account.models import UserSubmission
        from voice_agent.services import appointment_service as svc
        booking = {
            "first_name": "Nikhil", "last_name": "Joshi", "phone": "7984265299", "city": "Surat",
            "pincode": "395001", "country": "India", "country_code": "IN", "message": "Tooth gap",
            "doctor_name": "Dr. Jay Patel",
        }
        with patch.object(UserSubmission.objects, "create") as create:
            new = await svc.submit_consultation_appointment(dict(booking))
            lead_id = new["details"]["submission_id"]
            self.assertEqual(new["status"], "success")
            self.assertEqual(new["details"]["api_id"], lead_id)
            # edit: the same API lead, fields not repeated come from what that lead holds
            edit = await svc.submit_consultation_appointment({"submission_id": lead_id, "api_id": lead_id,
                                                               "is_update": True, "phone": "7984265299",
                                                               "first_name": "Nikhil", "city": "Surat",
                                                               "pincode": "395001", "message": "Tooth pain"})
            self.assertEqual(edit["details"]["id"], lead_id)
            self.assertTrue(edit["details"]["is_update"])
            self.assertEqual(edit["details"]["doctor_name"], "Dr. Jay Patel")
            cancel = await svc.submit_consultation_appointment({"api_id": lead_id, "is_cancel": True,
                                                                 "phone": "7984265299"})
            self.assertEqual(cancel["details"]["id"], lead_id)
            # booking again after the cancel is a NEW lead (another doctor: the same one within 30 s is a duplicate)
            again = await svc.submit_consultation_appointment(dict(booking, api_id=lead_id, is_update=True,
                                                                   doctor_name="Dr. Priyanka Kathiriya"))
            self.assertNotEqual(again["details"]["id"], lead_id)
        create.assert_not_called()

    async def test_voice_gujarati_reopen_and_indian_pincode_succeeds_after_decline(self):
        self.conversation._set_country("IN")
        self.session.consultation_offered = True
        self.assertEqual(self.gemini.set_patient_location({"decline_booking": True})["status"], "booking_declined")
        self.assertTrue(self.session.consultation_declined)

        # Explicit Gujarati reopen in voice mode clears consultation_declined
        self.session.current_voice_turn_id = 13
        self.conversation.update_session_memory("મારે હવે એપોઈન્ટમેન્ટ બુક કરવી છે.", [], voice_transcript_turn=13)
        self.assertFalse(self.session.consultation_declined)
        self.assertTrue(self.session.consultation_agreed)
        self.assertEqual(self.session.booking_slots.get("country_code"), "IN")

        # Even if voice transcript did not match reopen, once Riya asks pincode and India is active, find_nearest_dentists reopens
        self.session.consultation_declined = True
        self.session.pincode_asked_by_bot = True
        self.session.current_voice_turn_id = 15
        socket = AsyncMock()
        socket.__aiter__.return_value = [json.dumps({"toolCall": {"functionCalls": [
            {"name": "find_nearest_dentists", "id": "pin_394130", "args": {"pincode": "394130"}},
        ]}})]
        with patch("voice_agent.services.dentist_service.validate_pincode_online", return_value=(True, "Surat", "")), \
                patch("voice_agent.services.dentist_service.get_pincode_city_info", return_value={"canonical_city": "Surat", "display_city": "Surat", "area": "Sayan"}):
            await self.gemini.gemini_recv_loop(socket)
        self.assertFalse(self.session.consultation_declined)
        result = json.loads(socket.send.await_args.args[0])["toolResponse"]["functionResponses"][0]["response"]["result"]
        self.assertEqual(result["status"], "need_city_confirmation")
        self.assertEqual(result["pincode"], "394130")

    def test_apply_frontend_slots_clears_concern_matching_name(self):
        self.session.user_concern = "Nikhil"
        self.session.booking_slots["message"] = "Nikhil"
        self.conversation.apply_frontend_slots({"userName": "Nikhil"}, from_sync=True)
        self.assertEqual(self.session.user_name, "Nikhil")
        self.assertEqual(self.session.user_concern, "")
        self.assertEqual(self.session.booking_slots.get("message"), "")




class SpeechToSpeechBookingTests(unittest.IsolatedAsyncioTestCase):
    """Voice bookings use what Gemini heard (tool args) and the dentist API's doctor names - never caption guesses."""

    API = [
        {"name": "Dr. Chaitali Parikh", "address": "Prahlad Nagar, Ahmedabad, Gujarat - 380015", "clinic_name": "House Of Dontics"},
        {"name": "Dr. Kaveena Parikh", "address": "Alkapuri, Vadodara, Gujarat", "clinic_name": "Smile Studio"},
        {"name": "Dr. Jigar Thakkar", "address": "Ahmedabad, Gujarat", "clinic_name": "Dental Care"},
    ]

    def setUp(self):
        import time
        from voice_agent.services import dentist_service as ds
        self.ds = ds
        self.api_patch = patch.multiple(ds, _LAST_GOOD_DENTISTS=list(self.API), _LAST_GOOD_AT=time.time(),
                                        _LAST_API_FAILURE_AT=0.0)
        self.api_patch.start()
        self.addCleanup(self.api_patch.stop)
        self.session = Session()
        self.send = AsyncMock()
        self.gemini = GeminiClient(self.session, self.send, AsyncMock())
        self.conversation = ConversationManager(self.session, self.send, self.gemini)
        self.gemini.conversation_manager = self.conversation

    def test_doctor_names_come_from_the_api_list(self):
        from voice_agent.services.appointment_service import is_matched_doctor
        self.assertEqual(is_matched_doctor("Dr. Chaitali Parikh"), "Dr. Chaitali Parikh")
        self.assertEqual(is_matched_doctor("chaitali parikh", city="Vadodara"), "Dr. Chaitali Parikh")
        # Only the surname fits two doctors: no guess, unless Riya listed just one of them
        self.assertEqual(is_matched_doctor("Parikh"), "")
        self.assertEqual(is_matched_doctor("Dr. Parikh", preferred=[{"name": "Dr. Chaitali Parikh"}]), "Dr. Chaitali Parikh")
        # Static spelling "Dr. Jigar P. Thakkar" maps to the API's "Dr. Jigar Thakkar"
        self.assertEqual(is_matched_doctor("Dr. Jigar P. Thakkar"), "Dr. Jigar Thakkar")
        # A doctor only the static list has (removed from the website) is never booked
        self.assertEqual(is_matched_doctor("Dr. Hafsha Saiyed"), "")

    def test_static_list_is_used_only_while_the_api_is_down(self):
        import time
        from voice_agent.services.appointment_service import is_matched_doctor
        with patch.multiple(self.ds, _LAST_GOOD_DENTISTS=[], _LAST_API_FAILURE_AT=time.time()):
            self.assertEqual(is_matched_doctor("Dr. Hafsha Saiyed"), "Dr. Hafsha Saiyed")

    def test_check_doctor_asks_which_one_for_a_shared_surname(self):
        result = self.gemini.check_doctor({"doctor_name": "Dr. Parikh"})
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual({o["name"] for o in result["options"]}, {"Dr. Chaitali Parikh", "Dr. Kaveena Parikh"})
        self.session.recommended_dentists = [{"name": "Dr. Chaitali Parikh"}]
        result = self.gemini.check_doctor({"doctor_name": "Dr. Parikh"})
        self.assertEqual(result["doctor_name"], "Dr. Chaitali Parikh")
        self.assertEqual(result["clinic_city"], "Ahmedabad")
        self.assertEqual(self.session.booking_slots["doctor_name"], "Dr. Chaitali Parikh")

    def test_voice_caption_cannot_overwrite_patient_details(self):
        bs = self.session.booking_slots
        bs.update({"country": "India", "country_code": "IN", "city": "Pithoragarh", "pincode": "262520"})
        self.session.current_voice_turn_id = 9
        self.session.consultation_agreed = True
        for caption in ("Dr. Chaitali Parikh", "Maja bhau", "मेरा नाम राहुल है और मैं भुज में रहता हूँ", "my pincode is 380015"):
            self.conversation.update_session_memory(caption, [], voice_transcript_turn=9)
        self.assertEqual((bs["city"], bs["pincode"], bs["doctor_name"]), ("Pithoragarh", "262520", ""))
        self.assertEqual((self.session.user_name, bs["first_name"]), ("", ""))

    def test_caption_guard_blocks_only_its_own_thread(self):
        import threading
        from voice_agent.ai.session_manager import caption_guard
        bs = self.session.booking_slots
        with caption_guard():
            bs["doctor_name"] = "Dr. Kaveena Parikh"
            bs["city"] = "Vadodara"
            self.session.user_concern = "बहुत माज ज्ञानी समस्या से"
            self.session.asking_for_field = "phone"  # flow state still updates
            tool = threading.Thread(target=bs.__setitem__, args=("doctor_name", "Dr. Chaitali Parikh"))
            tool.start()
            tool.join()
        self.assertEqual(bs["doctor_name"], "Dr. Chaitali Parikh")
        self.assertEqual(bs["city"], "")
        self.assertEqual(self.session.user_concern, "")
        self.assertEqual(self.session.asking_for_field, "phone")
        bs["city"] = "Ahmedabad"  # outside the guard (tools, typed chat) writes normally
        self.assertEqual(bs["city"], "Ahmedabad")

    def test_live_review_summary_requires_what_gemini_heard(self):
        from voice_agent.gemini.client import _live_tool_declarations
        decl = next(d for d in _live_tool_declarations() if d["name"] == "prepare_review_summary")
        self.assertTrue({"phone", "name", "concern"} <= set(decl["parameters"]["required"]))

    def test_cost_counts_unsplit_tokens_at_the_audio_rate_and_shows_rupees_per_minute(self):
        from voice_agent.gemini.client import calculate_live_usage_cost, format_live_usage_cost
        totals = {"in_text": 1_000_000, "in_unsplit": 1_000_000, "out_unsplit": 100_000}
        with patch.dict("os.environ", {"USD_INR_RATE": "90", "LIVE_COST_BUDGET_INR_PER_MIN": "14"}):
            cost = calculate_live_usage_cost(totals)
            self.assertAlmostEqual(cost["total_usd"], 0.75 + 3.0 + 1.2, places=9)
            line = format_live_usage_cost(totals, minutes=10)
        self.assertIn("unsplit_in/out=1000000/100000", line)
        self.assertIn("INR 44.55/min (budget 14) OVER BUDGET", line)

    async def test_usage_record_adds_tokens_missing_from_the_modality_breakdown(self):
        self.gemini._record_live_usage({
            "promptTokenCount": 1000, "responseTokenCount": 120,
            "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 900}, {"modality": "AUDIO", "tokenCount": 60}],
            "responseTokensDetails": [{"modality": "AUDIO", "tokenCount": 100}],
        })
        totals = self.session.live_usage_totals
        self.assertEqual((totals["in_unsplit"], totals["out_unsplit"]), (40, 20))


class LiveCallFixesTests(unittest.IsolatedAsyncioTestCase):
    """From the Spain test call on 2026-11-25."""

    def setUp(self):
        self.session = Session()
        self.session.current_language = "gu-IN"
        self.session.consultation_agreed = True
        self.session.asking_for_field = "country"
        self.send = AsyncMock()
        self.gemini = GeminiClient(self.session, self.send, AsyncMock())
        self.conversation = ConversationManager(self.session, self.send, self.gemini)
        self.gemini.conversation_manager = self.conversation

    async def test_country_and_postal_code_in_one_call_are_both_saved(self):
        self.session.current_voice_turn_id = 7
        with patch.object(countries, "lookup_postal_places", return_value=("Madrid",)):
            reply = self.gemini.set_patient_location({"country": "Spain", "postal_code": "28001"})
        self.assertEqual(self.session.booking_slots["country_code"], "ES")
        self.assertEqual(reply["status"], "confirm_city")
        self.assertIn("Madrid", reply["say_now"])

    async def test_postal_code_before_the_country_asks_riya_to_resend_the_heard_country(self):
        self.session.current_voice_turn_id = 7
        reply = self.gemini.set_patient_location({"postal_code": "28001"})
        self.assertEqual(reply["status"], "country_needed")
        self.assertIn("AND this postal_code", reply["message"])

    async def test_browser_caption_sync_during_a_voice_call_changes_no_patient_details(self):
        self.session.add_transcript_turn("model", "Namaste! What is your name?")
        self.session.add_transcript_turn("user", "Notma beta chali gayi hai.")
        self.session.user_name = "નિખિલ"
        self.session.user_concern = "પેઢામાં સોજાની સમસ્યા"
        self.session.last_review_summary_slots = {"user_name": "Nikhil", "first_name": "Nikhil",
                                                  "message": "Gum swelling issues", "user_concern": "Gum swelling issues"}
        await self.conversation.handle_client_json({
            "type": "sync_frontend_slots", "isVoiceMode": True,
            "slots": {"name": "નિખિલ", "message": "પેઢામાં સોજા ાની સમસ્યા", "profession": "Photographer"},
        }, "")
        self.assertEqual(self.session.user_concern, "પેઢામાં સોજાની સમસ્યા")
        self.assertEqual(self.session.last_review_summary_slots["user_name"], "Nikhil")
        self.assertEqual(self.session.last_review_summary_slots["message"], "Gum swelling issues")
        self.assertEqual(self.session.user_profession, "Photographer")


class CountryCorrectionAfterBookingTests(unittest.TestCase):
    def setUp(self):
        self.session = Session()
        self.session.current_language = "en-IN"
        self.session.consultation_agreed = True
        self.gemini = GeminiClient(self.session, AsyncMock(), AsyncMock())
        self.conversation = ConversationManager(self.session, AsyncMock(), self.gemini)
        self.gemini.conversation_manager = self.conversation
        self.conversation._set_country("IN")
        self.session.booking_slots.update(first_name="Nikhil", message="Gum issue", city="Surat", pincode="394130",
                                          phone="7984265299", doctor_name="Dr. Hafsha Saiyed")
        self.session.asking_for_field = None

    def say(self, **args):
        self.session.current_voice_turn_id += 1
        return self.gemini.set_patient_location(args)

    def test_usa_correction_switches_country_and_asks_for_the_5_digit_zip(self):
        # "USA" is a short alias: inside "change country to USA" it was not recognised and the call stayed India
        result = self.say(country_correction=True, country="USA")
        self.assertEqual(self.session.booking_slots["country_code"], "US")
        self.assertIn("5-digit ZIP", result["say_now"])
        self.assertEqual(self.session.booking_slots["pincode"], "")
        # An unknown ZIP keeps the patient in the USA (it used to fall back to the Indian 6-digit pincode question)
        result = self.say(postal_code="42015")
        self.assertEqual(self.session.booking_slots["country_code"], "US")
        self.assertNotIn("6", result["say_now"])
        result = self.say(postal_code="11201")
        self.assertEqual(result["status"], "confirm_city")
        self.assertIn("Brooklyn", result["say_now"])

    def test_typed_country_edit_with_a_short_alias_is_recognised_but_not_the_pronoun_us(self):
        self.assertEqual(countries.resolve_country("change country to USA"), "US")
        self.assertEqual(countries.resolve_country("my country is UK"), "GB")
        self.assertIsNone(countries.resolve_country("please send it to us"))
