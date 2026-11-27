import os
import time
import re
import copy
import json
import base64
import asyncio
from uuid import uuid4
import httpx
import websockets
from websockets.exceptions import ConnectionClosed
from voice_agent.utils.constants import GEMINI_LIVE_MODEL, GEMINI_TEXT_MODEL, GEMINI_VOICE_NAME, get_live_model_name
from voice_agent.utils.helpers import clean_assistant_text, clean_hallucinations, extract_slots_from_review_summary
from voice_agent.navigation.commands import detect_best_tag, detect_best_tag_with_fallback
from voice_agent.audio.transcoder import wrap_pcm_to_wav_base64
from voice_agent.utils.ios_debug import ios_debug_log
from voice_agent.audio.transcriber import transcribe_voice_data
from voice_agent.services.appointment_service import submit_consultation_appointment, CERTIFIED_CITIES

from voice_agent.utils.helpers import is_cancel_submit, is_explicit_submit_command, is_affirmative_submit, is_cancel_response_text, is_submit_response_text
from voice_agent.utils.helpers import is_submit_review_summary, is_valid_indian_mobile, get_review_summary_problem
from voice_agent.utils.helpers import normalize_mobile, phone_from_user_turns
from voice_agent.utils.helpers import consultation_declined_in_text, consultation_requested_in_text


from voice_agent.utils import country_utils as cu


def booking_phone_ok(phone, slots):
    """Mobile number valid for the booking's country (India: 10 digits starting 6-9)."""
    if cu.is_international(slots or {}):
        return bool(cu.normalize_phone(phone, (slots or {}).get("country_code")))
    return is_valid_indian_mobile(phone)


def booking_pin_ok(pin, slots):
    """India: 6-digit pincode required. Abroad the postal code is optional (UAE / Qatar have none)."""
    if cu.is_international(slots or {}):
        return True
    return len("".join(filter(str.isdigit, str(pin or "")))) == 6


def build_summary_correction_note(problem, bad_phone=""):
    """Instruction for Gemini to speak a correction itself (same voice, same language) instead of the server
    appending a silent text bubble in a guessed language."""
    if problem == "phone_invalid":
        ask = (f"The phone number {bad_phone} is NOT a valid Indian mobile number (it must be exactly 10 digits and start with 6, 7, 8 or 9). "
               "Briefly apologise, say that number is not valid, and ask the patient to say their 10-digit mobile number again.")
    elif problem == "phone_mismatch":
        said_wrong, _, said_right = (bad_phone or "").partition("|")
        return (
            "[BACKEND NOTE - not spoken by the patient. Do not read this note aloud.] "
            f"Your summary used mobile number {said_wrong}, but the patient said {said_right}. The summary must NOT be submitted. "
            f"Briefly apologise and recite the COMPLETE review summary again with mobile number {said_right}, ending with the "
            "full sentence asking the patient to say 'submit' or 'cancel'."
        )
    elif problem == "phone_unheard":
        ask = (f"The patient never actually said the number {bad_phone} - you may have guessed it. Ask the patient to say "
               "their 10-digit mobile number again slowly. NEVER invent or guess a phone number.")
    elif problem == "city_mismatch":
        pin, _, pin_city = (bad_phone or "").partition("|")
        ask = (f"The city in the summary does not match pincode {pin}, which belongs to {pin_city}. "
               f"Ask ONLY: 'Based on your pincode {pin}, you reside in {pin_city} area, right?' After the patient says yes, "
               f"use {pin_city} as the city and recite the corrected summary.")
    elif problem == "phone_missing":
        ask = "No valid 10-digit mobile number has been given yet. Ask the patient for their 10-digit mobile number."
    elif problem == "not_submitted":
        return (
            "[BACKEND NOTE - not spoken by the patient. Do not read this note aloud.] "
            "The appointment has NOT been submitted yet: submission only happens after the patient says 'submit' to a complete review summary. "
            "Briefly correct yourself, then recite the complete review summary (name, phone, city, pincode, concern, doctor) "
            "and ask the patient to say 'submit' or 'cancel'."
        )
    else:
        field = {"name": "name", "pincode": "6-digit area pincode", "city": "city", "concern": "dental concern"}.get(problem, problem)
        ask = f"The patient's {field} is missing or unclear. Ask the patient only for their {field}."
    return (
        "[BACKEND NOTE - not spoken by the patient. Do not read this note aloud.] "
        "Your last review summary is NOT valid and must NOT be submitted. "
        f"{ask} Do NOT recite the summary or ask to submit in this reply. "
        "Reply in one or two short sentences."
    )


# Voice only, appended LAST to the system prompt so it overrides the shared prompt's Step 6 template and its many
# "re-recite the full review summary" instructions (those made Riya build the summary herself and only correct the
# phone number afterwards). The gatekeeper runs BEFORE any summary is spoken.
LIVE_CITY_CONFIRMATION = (
    "After the patient answers the city confirmation question in the live audio, call set_patient_location "
    "before speaking. Pass confirmation='yes' for 'right', 'correct', 'yes', or an equivalent affirmative answer. "
    "Pass confirmation='no' for a rejection, or postal_code if they gave a corrected code. "
    "Wait for the tool to save the city before asking for the mobile number."
)
LIVE_PHONE_QUESTION = re.compile(
    r"\b(?:mobile|phone|contact)\s+number\b|\b(?:provide|share|tell me)\b[^?]*\b(?:mobile|phone)\b"
    r"|मोबाइल नंबर|मोबाईल नंबर|फ़ोन नंबर|फोन नंबर|મોબાઇલ નંબર|મોબાઈલ નંબર|ફોન નંબર",
    re.IGNORECASE,
)

VOICE_REVIEW_GATEKEEPER_RULE = (
    "\n\n=========================================\n"
    "VOICE REVIEW SUMMARY GATEKEEPER (FINAL RULE - OVERRIDES EVERY OTHER INSTRUCTION ABOVE):\n"
    "- Language switches never need a tool of their own: just reply in the patient's language (the backend follows "
    "your reply). Only when you are already calling set_patient_location, prepare_review_summary or another booking "
    "tool in a turn where the patient switched language, add set_reply_language in that SAME tool call, before the "
    "booking tool, so its next question or summary uses that language. Never call set_reply_language alone, "
    "including when the patient gives their name or concern. Continue the current step.\n"
    "- In this voice call you NEVER compose an appointment review summary yourself. Wherever the instructions above say "
    "'present', 'recite' or 're-recite' the review summary (Step 6, Step 7, after any update), do this instead: call the "
    "prepare_review_summary tool FIRST, before you say anything, and then speak ONLY what it returns.\n"
    "- For international bookings the city question comes first. " + LIVE_CITY_CONFIRMATION + "\n"
    "- If prepare_review_summary returns 'location_pending', follow its 'next_tool' immediately before speaking. "
    "Use the most recent answer you heard to the location question. If you heard confirmation earlier, process it "
    "now. If the patient has not answered or you are unsure, use set_patient_location to ask once.\n"
    "- As soon as the patient says their mobile number (or any number when you asked for it - even if it sounds too long "
    "or too short), call prepare_review_summary with the number exactly as you heard it, BEFORE replying. Do not judge "
    "or fix the number yourself. For international bookings, pass the exact digits you hear in the live audio. "
    "The backend validates the number for the selected country. If you cannot hear it clearly, ask the patient to repeat.\n"
    "- Pass name and concern as YOU understood them from the patient (you hear the patient directly; the backend's "
    "speech transcript is often wrong). The concern is the dental problem the patient described - never a yes/no reply.\n"
    "- status 'ok': speak 'say_exactly' word for word and COMPLETELY, to the last word of the sentence asking to say "
    "'submit' or 'cancel'. It is deliberately short: do NOT read out the details (they are shown on screen).\n"
    "- status 'ask_again': speak ONLY 'say_now' - no summary, no details, no submit/cancel line.\n"
    "- NEVER call prepare_review_summary before the patient has said their mobile number. Before that, follow the normal "
    "booking steps (concern -> consultation offer -> country -> local postal code and city -> mobile number). Call it again only if the patient "
    "changes a detail AFTER the summary was shown.\n"
    "- COUNTRY GATE: After clear agreement to book, call set_patient_location with ask_country=true and speak its question. "
    "Wait for the patient's country answer and call set_patient_location again before asking for a postal code. "
    "Continue with the Indian pincode flow only after the tool returns status 'india'. If agreement is unclear, clarify the booking offer first.\n"
    "- If the patient declines booking, call set_patient_location with decline_booking=true before replying. "
    "Continue helping with dental questions and leave booking closed until they explicitly ask to book again. "
    "When they do, call set_patient_location with ask_country=true and reopen_requested=true.\n"
    "=========================================\n"
    "STAY ON TOPIC (FINAL RULE): you are ONLY Ultimate Smile Design's smile & dental consultant. Talk only about teeth, "
    "smiles, dental treatments, Ultimate Smile Design and the appointment. If the patient's words are about anything else "
    "(weather, clouds, rain, vehicles, their business, news, general knowledge...), do NOT explain, discuss or ask "
    "questions about that topic - not even one sentence. Acknowledge in a few words and bring the talk back, e.g. ask "
    "whether they have any question about their teeth/smile or the appointment. If you simply did not understand the "
    "patient (speech is often misheard), politely ask them to repeat - never invent a topic from a misheard word. The "
    "profession answer is NOT off-topic: reply in 2-3 warm sentences that connect what they do every day to Ultimate "
    "Smile Design with that profession's analogy from the CONNECTION rule (e.g. Architect -> proportion, balance & "
    "harmony: 'As an architect you know how proportion and balance make a design work as a whole - we design your "
    "smile the same way, around your face and personality.'). Never a bare 'thank you', never a question about their "
    "work, never pressure to book."
)


VOICE_LANGUAGE_RULE = (
    "Reply in the language the patient just spoke, starting with THIS reply: when they switch (to Hindi, Gujarati, "
    "English or any supported language), switch with them at once, with no tool call. Judge the language from the "
    "grammar words of their sentence (hai, mera, mujhe / che, maru, mane / is, my, I, can you...), never from English "
    "dental words, names or numbers. English counts too: a full English sentence in a Hindi/Gujarati call (e.g. 'Can "
    "you tell me what is the difference?') gets an English reply, while English dental words inside a Hindi/Gujarati "
    "sentence do not change the language. A name alone, a place, a number, or a brief acknowledgement such as yes, OK, "
    "haan or ji keeps the current language. Judge this from the patient's audio, regardless of caption script. "
    "Gujarati and Hindi sound alike and Gujarati speakers often mix in Hindi words: words like chhe, maru/maro, "
    "tamaru, nathi, shu, kem, barabar or a trailing 'ne' mean Gujarati, so do not switch a Gujarati call to Hindi "
    "for a mixed phrase. But a full Hindi sentence with no Gujarati words (main ... rehta hoon, mere ko ... karao, "
    "... hai kya?) means the patient switched to Hindi: reply in Hindi at once. Switching is never one-way: follow "
    "every switch, as often as the patient switches. Never call set_reply_language on its own (not for a name, concern or question); only when "
    "you are already calling a booking tool in a turn where the language changed, add it to that same tool call.\n"
    # Live docs: an accent is only honoured when stated together with the output language
    "OUTPUT LANGUAGE AND ACCENT (every reply): English replies are INDIAN ENGLISH, spoken with a clear Indian accent "
    "like a young educated woman from Gujarat or Mumbai (Indian vowels, Indian 't'/'d', Indian rhythm), never an "
    "American or British accent. Hindi replies are spoken like a native Hindi speaker, Gujarati replies like a native "
    "Gujarati speaker from Ahmedabad or Surat, every other language like a native speaker of that state. "
    "Speak at a brisk, lively pace (slower only for digits, names and the review summary).\n"
    # Gujarati replies sounded translated from English, with a stiff, flat ending ("...સમજાવી શકશો?")
    "SPEAK NATIVELY, NEVER AS A TRANSLATION: build every sentence the way a native speaker of that language says it "
    "on a phone call, with everyday spoken words and natural word order, never a word-for-word translation of an "
    "English sentence and never stiff textbook forms. Gujarati examples: 'કહો ને', 'સમજાવું?', 'બરાબર ને?', 'ચાલશે?'; "
    "Hindi: 'बताइए ना', 'समझा दूँ?', 'ठीक है ना?'. Keep the same warm tone and Indian melody from the first word to "
    "the last word, including the question at the end: it rises gently and warmly, never turns flat or formal."
)
VOICE_LANGUAGE_NAMES = {
    "en": {"english", "अंग्रेजी", "अंग्रेज़ी"}, "hi": {"hindi", "हिंदी", "हिन्दी"},
    "gu": {"gujarati", "ગુજરાતી"}, "mr": {"marathi", "मराठी"}, "bn": {"bengali", "বাংলা"},
    "ta": {"tamil", "தமிழ்"}, "te": {"telugu", "తెలుగు"}, "kn": {"kannada", "ಕನ್ನಡ"},
    "ml": {"malayalam", "മലയാളം"}, "pa": {"punjabi", "ਪੰਜਾਬੀ"}, "or": {"odia", "ଓଡ଼ିଆ"},
}
# Live context trimming thresholds are computed dynamically after tool declarations below.
from voice_agent.retrieval.knowledge_loader import LIVE_INLINE_KNOWLEDGE  # noqa: E402

# Words that mark a phrase as Gujarati even when it is captioned in Devanagari or Latin script
GUJARATI_MARKERS = {
    "che", "chhe", "chhu", "maru", "maro", "tamaru", "tamaro", "tamari", "nathi", "shu", "kem",
    "छे", "छू", "मारू", "मारु", "मारो", "तमारू", "तमारु", "तमारो", "नथी", "शुं", "केम",
}

# Riya's own reply transcript tells which language she really spoke (Gemini follows the patient natively):
# Unicode script block -> language. Devanagari is Hindi unless Marathi words show up.
REPLY_SCRIPT_LANGUAGES = (
    ("gu", "઀", "૿"), ("pa", "਀", "੿"), ("bn", "ঀ", "৿"), ("or", "଀", "୿"),
    ("ta", "஀", "௿"), ("te", "ఀ", "౿"), ("kn", "ಀ", "೿"), ("ml", "ഀ", "ൿ"),
    ("hi", "ऀ", "ॿ"),
)
MARATHI_MARKERS = {"आहे", "आहेत", "आहात", "तुम्ही", "तुमचे", "तुमची", "तुमचा", "माझे", "माझा", "माझी", "नाही", "आपल्या"}
ACKNOWLEDGEMENT_WORDS = {"ok", "okay", "yes", "no", "ji", "haan", "ha", "sure", "right", "जी", "हाँ", "हां",
                         "हूँ", "ओके", "ठीक", "है", "હા", "જી", "ઓકે", "ઠીક", "છે"}
# Hindi-only grammar words in a Devanagari caption. Left out on purpose: words Gujarati shares or that the
# captioner writes for Gujarati speech (नहीं, करो, आप, के, हूं ~ Gujarati हुं "I").
HINDI_MARKERS = {"मैं", "मैंने", "मेरा", "मेरी", "मेरे", "मुझे", "है", "हैं", "क्या", "कराओ", "करवाओ", "करवा", "कराना",
                 "करना", "करूंगा", "करूँगा", "चाहिए", "रहता", "रहती", "तुम्हारा", "तुम्हारी", "तुम्हारे", "आपका",
                 "आपकी", "में", "का", "की", "को", "से", "और", "था", "थी", "हम", "हमें"}
ENGLISH_FUNCTION_WORDS = {"the", "is", "i", "my", "you", "your", "what", "how", "can", "please", "would", "to", "and",
                          "for", "me", "do", "are", "it", "this", "have", "we", "our", "with", "of", "a", "that"}

VOICE_LANGUAGE_TOOL = {
    "name": "set_reply_language",
    "description": "Never call this on its own. Only together with a booking tool (set_patient_location, "
                   "prepare_review_summary...) in the same tool call, when the patient switched language in that turn, "
                   "so the tool's scripted question uses the new language. Every other reply just follows the "
                   "patient's language without it.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "language": {"type": "STRING", "enum": list(VOICE_LANGUAGE_NAMES)},
            "spoken_phrase": {"type": "STRING", "description": "The exact phrase you heard in the patient's audio."},
            "language_cue": {"type": "STRING", "description": "Quote the sentence wording that identifies the language (e.g. 'mera naam'), or the language explicitly requested. Exclude names, places, numbers and acknowledgements. Leave empty if those were all you heard."},
        },
        "required": ["language", "spoken_phrase", "language_cue"],
    },
}


from voice_agent.retrieval.knowledge_loader import list_knowledge_topics, lookup_knowledge

LOOKUP_KNOWLEDGE_TOOL = {
    "name": "lookup_knowledge",
    "description": "Fetch the Knowledge Base answer (voice_response, follow_up, rules) for the patient's question. "
                   "Call it ONCE per question, before answering, with every intent the question needs.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "question": {"type": "STRING",
                         "description": "The patient's question or statement in short English, e.g. 'difference "
                                        "between smile designer and my dentist' or 'patient is an AI engineer'."},
            "intents": {"type": "ARRAY", "items": {"type": "STRING"},
                        "description": "The 1-3 intent names from the topic index that match the question. "
                                       "Omit only if none fits; the question is then matched for you."},
            "topics": {"type": "ARRAY", "items": {"type": "STRING", "enum": list_knowledge_topics()},
                       "description": "Optional: the topics of those intents."},
        },
        "required": ["question"],
    },
}

APPOINTMENT_TOOL_DECLARATION = {
    "functionDeclarations": [
        {
            "name": "submit_appointment_booking",
            "description": "Submits a finalized patient dental consultation appointment booking to the Ultimate Smile Design clinic team after details (first_name, last_name, email, phone, city, pincode, message, doctor_name) have been verified with the patient.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "first_name": {"type": "STRING", "description": "Patient's confirmed first name"},
                    "last_name": {"type": "STRING", "description": "Patient's last name (or empty if not provided)"},
                    "email": {"type": "STRING", "description": "Patient's email address (optional, leave empty string if not provided)"},
                    "phone": {"type": "STRING", "description": "Patient's confirmed mobile number (India: 10 digits starting 6-9; other countries: the national number for their country)"},
                    "city": {"type": "STRING", "description": "Patient's confirmed residence city (MUST be the patient's residence city where they live, e.g. Bhavnagar, NEVER the doctor's clinic city)"},
                    "pincode": {"type": "STRING", "description": "Patient's confirmed 6-digit area pincode (India) or postal code (other countries; may be empty where the country has none)"},
                    "message": {"type": "STRING", "description": "Patient's dental concern or consultation request notes"},
                    "doctor_name": {"type": "STRING", "description": "USD Authorised Dentist/Doctor name requested for the consultation (must be a verified USD authorised smile designer)"},
                    "is_cancel": {"type": "BOOLEAN", "description": "Whether the user requested to cancel the booking (true) or submit it (false)"}
                },
                "required": ["first_name", "phone", "city", "pincode", "message", "doctor_name"]
            }
        },
        {
            "name": "prepare_review_summary",
            "description": "GATEKEEPER - call it ONLY at the last booking step: right after the patient tells you their mobile number (call it even if the number sounds too long or too short), and again if the patient changes a detail AFTER the summary was shown. NEVER call it earlier (not after the name, concern, pincode or doctor) - it must be called BEFORE you speak the appointment review summary. NEVER recite a review summary yourself. The backend checks the mobile number against what the patient actually said and checks every detail. Pass name and concern as YOU understood them from the patient. If status is 'ok', speak 'say_exactly' word for word and COMPLETELY up to the last word of the sentence asking the patient to say submit or cancel; do NOT read out the details (they are shown on screen). If status is 'ask_again', do NOT speak any summary: say ONLY the 'say_now' text and wait.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "phone": {"type": "STRING", "description": "The complete mobile number exactly as heard, including any leading zero or country calling code the patient said. Pass an empty string when reviewing an update that did not include a new phone number."},
                    "doctor_name": {"type": "STRING", "description": "The USD doctor the patient chose, or empty if our team should guide them"},
                    "name": {"type": "STRING", "description": "Patient's name as YOU understood it from the patient (the backend transcript is unreliable), in the patient's language/script"},
                    "concern": {"type": "STRING", "description": "Patient's dental problem as YOU understood it, short, in the patient's language (e.g. 'દાંતમાં દુખાવો'). It is the problem they described - NEVER a yes/no answer like 'હા' / 'करू ने' / 'ok'"},
                    "name_english": {"type": "STRING", "description": "The patient's name in English letters (e.g. 'Nikhil'), for the clinic CRM"},
                    "concern_english": {"type": "STRING", "description": "The same dental problem in short plain English (e.g. 'Tooth pain', 'Gaps between teeth'), for the clinic CRM"}
                },
                "required": ["phone"]
            }
        },
        {
            "name": "set_patient_location",
            "description": "Call with ask_country=true as soon as the patient clearly agrees to book. Call again after hearing their country in the live audio. For international bookings, also call for their postal code, city confirmation, or city answer. Ask the patient to repeat if unclear. Speak only 'say_now' when provided.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "ask_country": {"type": "BOOLEAN", "description": "True only when the patient has just clearly agreed to book and you need to ask their country before any postal code."},
                    "decline_booking": {"type": "BOOLEAN", "description": "True when you hear the patient decline an appointment they have not submitted."},
                    "reopen_requested": {"type": "BOOLEAN", "description": "True only when the patient explicitly asks to book again after declining."},
                    "country": {"type": "STRING", "description": "Country heard in the audio, in English (e.g. 'Australia' when the patient says 'Austrelia'), or an explicitly named city such as Dubai. Omit on postal and city turns."},
                    "country_correction": {"type": "BOOLEAN", "description": "True only when the patient explicitly says their previously selected country should change. Include the country they actually named."},
                    "postal_code": {"type": "STRING", "description": "The complete postal code or ZIP code you just heard, keeping all digits and letters, including leading zeroes"},
                    "postal_unavailable": {"type": "BOOLEAN", "description": "True only if the patient says they do not know or do not have their postal code"},
                    "city": {"type": "STRING", "description": "City the patient explicitly named when asked for their city"},
                    "confirmation": {"type": "STRING", "description": "The patient's actual yes/no response when asked to confirm the city returned by the postal lookup"}
                }
            }
        },
        {
            "name": "find_dentists_in_city",
            "description": "Finds the USD Authorised Smile Designers in ANOTHER city the patient wants a doctor in (e.g. 'I am going to Bharuch tomorrow, give me a Bharuch doctor'), nearest to the patient's own pincode / travel route first. Call it whenever the patient asks for a doctor in a city other than the one you listed doctors for. It does NOT change the patient's residence city or pincode. Speak the doctors it returns with their clinic city.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "city": {"type": "STRING", "description": "The city the patient wants a doctor in, in English letters (e.g. 'Bharuch')"}
                },
                "required": ["city"]
            }
        },
        {
            "name": "check_doctor",
            "description": "Only for a DOCTOR'S NAME (for a city name use find_dentists_in_city). Checks whether a doctor the patient names is a USD Authorised Smile Designer (in ANY city - the patient may choose a doctor in another city, e.g. Bharuch while living in Surat). ALWAYS call this when the patient names a doctor that is not one of the nearest doctors you just told them, BEFORE you reply. NEVER say a doctor is not authorised / not ours without calling it - the nearest-doctor list only shows 3 doctors near the pincode, not all of them.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "doctor_name": {"type": "STRING", "description": "The doctor's name as the patient said it, in English letters if you can (e.g. 'Hafsha Saiyed')"}
                },
                "required": ["doctor_name"]
            }
        },
        {
            "name": "find_nearest_dentists",
            "description": "Finds and returns the nearest USD Authorised Smile Designer dentists based on the patient's confirmed 6-digit area pincode. STRICT MANDATE: You are strictly forbidden from calling this tool unless the patient has explicitly and genuinely provided a 6-digit area postal pincode in the conversation. NEVER guess, assume, or auto-pick a pincode from city name! If patient only gave a city, ask for their 6-digit area pincode first. As soon as the patient gives a 6-digit pincode you MUST call this tool before replying: NEVER name doctors from memory or from the city list - doctor names (and each doctor's clinic city) may only come from this tool's result (sorted by road distance) or from check_doctor, which verifies any other doctor the patient names. Follow the tool result's 'say_now' / 'say_exactly' texts. A NEW pincode first returns only the area question ('need_city_confirmation'); after the patient answers it (yes), call this tool AGAIN with the same pincode to get the doctor list - never ask the area question twice.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "pincode": {"type": "STRING", "description": "Patient's confirmed 6-digit area postal pincode provided explicitly by the user"},
                    "offset": {"type": "INTEGER", "description": "Starting offset for pagination (0 for first 3, 3 for next 3, 6 for next 3)"}
                },
                "required": ["pincode"]
            }
        }
    ]
}

_LIVE_TOOL_OVERRIDES = {
    "set_reply_language": {
        "description": "Call ONLY together with a booking tool when the patient switched language in that turn, so the tool reply uses the new language. Never call alone.",
        "params": {
            "language_cue": "Quote wording identifying the language (e.g. 'mera naam'), or requested language. Exclude names, places, numbers, acknowledgements; empty if none.",
        },
    },
    "lookup_knowledge": {
        "description": "Fetch Knowledge Base answer (voice_response, follow_up, rules) ONCE per patient question before answering.",
        "params": {
            "question": "Patient's question/statement in short English (e.g. 'patient is an AI engineer').",
            "intents": "1-3 matching intent names from topic index; omit only if none fits.",
            "topics": "Optional: topics of those intents.",
        },
    },
    "submit_appointment_booking": {
        "description": "Submit finalized consultation booking after details are verified with the patient and they confirm submit or cancel.",
        "params": {
            "first_name": "Patient's confirmed first name",
            "last_name": "Patient's last name (or empty)",
            "email": "Patient's email (optional, empty if none)",
            "phone": "Patient's confirmed mobile number (India: 10 digits starting 6-9; other countries: national number)",
            "city": "Patient's confirmed residence city (NEVER doctor's clinic city)",
            "pincode": "Confirmed 6-digit Indian pincode or international postal code (empty if country has none)",
            "message": "Patient's dental concern",
            "doctor_name": "USD Authorised Dentist name requested (empty if team guides)",
            "is_cancel": "True to cancel booking, false to submit",
        },
    },
    "prepare_review_summary": {
        "description": "GATEKEEPER: Call ONLY at the last booking step right after patient gives mobile number (even if short/long), or if details change AFTER summary shown. Never call earlier; never recite summary yourself. Pass name & concern as YOU heard them. Status 'ok': speak 'say_exactly' verbatim completely (no details). Status 'ask_again': speak ONLY 'say_now'.",
        "params": {
            "phone": "Exact mobile digits as heard incl. leading 0 or country code; empty if updating other fields.",
            "doctor_name": "Chosen USD doctor name, or empty if team should guide.",
            "name": "Patient's name as YOU heard it, in their language/script.",
            "concern": "Short dental problem in patient's language (NEVER yes/no like 'ok' or 'હા').",
            "name_english": "Patient's name in English letters for CRM.",
            "concern_english": "Dental problem in short plain English for CRM.",
        },
        # Voice: name and concern come only from what Gemini heard (captions do not fill them any more)
        "required": ["phone", "name", "concern", "name_english", "concern_english"],
    },
    "set_patient_location": {
        "description": "Call with ask_country=true when patient agrees to book. Call again after hearing country. For international bookings, also call for postal_code, city confirmation, or city. Speak only 'say_now' when given.",
        "params": {
            "ask_country": "True when patient just agreed to book and country is needed before postal code.",
            "decline_booking": "True when patient declines an unsubmitted appointment.",
            "reopen_requested": "True when patient explicitly asks to book again after declining.",
            "country": "Country heard in English (or named city like Dubai). Omit on postal/city turns.",
            "country_correction": "True only when patient explicitly changes previously selected country.",
            "postal_code": "Complete postal/ZIP code as heard, keeping all digits, letters, and leading zeroes.",
            "postal_unavailable": "True only if patient says they do not know or have no postal code.",
            "city": "City explicitly named when asked for city.",
            "confirmation": "Patient's yes/no answer when asked to confirm postal lookup city.",
        },
    },
    "find_dentists_in_city": {
        "description": "Find USD Authorised dentists in ANOTHER city the patient asks for (travel), without changing residence city/pincode. Speak returned doctors with clinic city.",
        "params": {
            "city": "Destination city in English letters (e.g. 'Bharuch').",
        },
    },
    "check_doctor": {
        "description": "For a DOCTOR'S NAME only (use find_dentists_in_city for cities). Call BEFORE replying whenever patient names any doctor not in nearest 3 list; never say a doctor is not ours without calling this.",
        "params": {
            "doctor_name": "Doctor's name as heard, in English letters if possible.",
        },
    },
    "find_nearest_dentists": {
        "description": "Find 3 nearest USD dentists for patient's explicitly provided 6-digit Indian pincode. NEVER guess a pincode from city. Follow 'say_now'/'say_exactly' verbatim. New pincode returns 'need_city_confirmation' first; after patient confirms yes, call AGAIN with same pincode for the list.",
        "params": {
            "pincode": "Explicitly provided 6-digit Indian area pincode.",
            "offset": "Pagination offset (0, 3, 6...).",
        },
    },
}


def _live_tool_declarations(include_knowledge=None):
    """Build Live-only function declarations with optional BLOCKING behavior and compact descriptions,
    without modifying APPOINTMENT_TOOL_DECLARATION used by Chat REST SSE."""
    if include_knowledge is None:
        include_knowledge = not LIVE_INLINE_KNOWLEDGE
    blocking = os.getenv("GEMINI_LIVE_BLOCKING_TOOLS", "1").strip().lower() not in ("0", "false", "no")
    compact = os.getenv("GEMINI_LIVE_COMPACT_PROMPT", "1").strip().lower() not in ("0", "false", "no")

    base = [
        VOICE_LANGUAGE_TOOL,
        *APPOINTMENT_TOOL_DECLARATION["functionDeclarations"],
        *([] if not include_knowledge else [LOOKUP_KNOWLEDGE_TOOL]),
    ]
    live_decls = copy.deepcopy(base)
    for decl in live_decls:
        if blocking:
            decl["behavior"] = "BLOCKING"
        if compact:
            override = _LIVE_TOOL_OVERRIDES.get(decl.get("name"))
            if override:
                if override.get("description"):
                    decl["description"] = override["description"]
                props = (decl.get("parameters") or {}).get("properties") or {}
                for p_name, p_desc in (override.get("params") or {}).items():
                    if p_name in props and isinstance(props[p_name], dict):
                        props[p_name]["description"] = p_desc
                if override.get("required") and decl.get("parameters"):
                    decl["parameters"]["required"] = list(override["required"])
    return live_decls


def _estimate_live_fixed_tokens():
    """Estimate fixed Gemini Live context tokens (system prompt + Live tools + gatekeeper/memory)."""
    try:
        from voice_agent.ai.prompt_builder import get_system_prompt
        prompt_chars = len(get_system_prompt(live=True) or "")
    except Exception:
        prompt_chars = 135000 if LIVE_INLINE_KNOWLEDGE else 75000
    tools_chars = len(json.dumps(_live_tool_declarations()))
    gatekeeper_chars = len(VOICE_REVIEW_GATEKEEPER_RULE) + 1200
    return max(4000, int((prompt_chars + tools_chars + gatekeeper_chars) / 3.6))


_LIVE_FIXED_TOKENS = _estimate_live_fixed_tokens()
LIVE_CONTEXT_TRIGGER_TOKENS = int(os.getenv("GEMINI_LIVE_CONTEXT_TRIGGER_TOKENS", str(_LIVE_FIXED_TOKENS + 10000)))
LIVE_CONTEXT_TARGET_TOKENS = int(os.getenv("GEMINI_LIVE_CONTEXT_TARGET_TOKENS", str(_LIVE_FIXED_TOKENS + 5000)))


def get_usd_inr_rate():
    try:
        return float(os.getenv("USD_INR_RATE", "92.9"))
    except (TypeError, ValueError):
        return 92.9


# Gemini 3.8 Live paid tier, USD per 1M tokens (Google model page, as of 2026-11-25)
LIVE_PRICE_PER_M = {"in_text": 0.75, "in_audio": 3.00, "out_text": 4.50, "out_audio": 12.00}


def get_live_cost_budget_inr_per_min():
    try:
        return float(os.getenv("LIVE_COST_BUDGET_INR_PER_MIN", "14"))
    except (TypeError, ValueError):
        return 14.0


def calculate_live_usage_cost(totals, usd_inr_rate=None):
    """Gemini 3.8 Live Paid Tier USD & INR cost from session usage totals.

    Every billed token is counted. promptTokenCount / responseTokenCount are what Google bills, but the per-modality
    breakdown (promptTokensDetails / responseTokensDetails) does not always add up to them (in one 8-minute call ~4%
    of the input was in no modality). Those 'unsplit' tokens are priced at the AUDIO rate, so the figure is the
    most the call can have cost - never less than the real bill."""
    totals = totals or {}
    rate = get_usd_inr_rate() if usd_inr_rate is None else float(usd_inr_rate)
    p = LIVE_PRICE_PER_M
    in_text = int(totals.get("in_text") or 0)
    in_audio = int(totals.get("in_audio") or 0)
    in_unsplit = int(totals.get("in_unsplit") or 0)
    out_text = int(totals.get("out_text") or 0)
    out_thoughts = int(totals.get("thoughtsTokenCount") or 0)
    out_audio = int(totals.get("out_audio") or 0)
    out_unsplit = int(totals.get("out_unsplit") or 0)
    tool_prompt = int(totals.get("toolUsePromptTokenCount") or 0)

    in_text_usd = ((in_text + tool_prompt) / 1_000_000.0) * p["in_text"]
    in_audio_usd = (in_audio / 1_000_000.0) * p["in_audio"]
    in_unsplit_usd = (in_unsplit / 1_000_000.0) * p["in_audio"]
    out_text_thoughts_usd = ((out_text + out_thoughts) / 1_000_000.0) * p["out_text"]
    out_audio_usd = (out_audio / 1_000_000.0) * p["out_audio"]
    out_unsplit_usd = (out_unsplit / 1_000_000.0) * p["out_audio"]
    total_usd = in_text_usd + in_audio_usd + in_unsplit_usd + out_text_thoughts_usd + out_audio_usd + out_unsplit_usd
    total_inr = total_usd * rate
    return {
        "in_text_tokens": in_text,
        "in_audio_tokens": in_audio,
        "in_unsplit_tokens": in_unsplit,
        "tool_prompt_tokens": tool_prompt,
        "out_text_tokens": out_text,
        "out_thoughts_tokens": out_thoughts,
        "out_audio_tokens": out_audio,
        "out_unsplit_tokens": out_unsplit,
        "in_text_usd": in_text_usd,
        "in_audio_usd": in_audio_usd,
        "in_unsplit_usd": in_unsplit_usd,
        "out_text_thoughts_usd": out_text_thoughts_usd,
        "out_audio_usd": out_audio_usd,
        "out_unsplit_usd": out_unsplit_usd,
        "total_usd": total_usd,
        "usd_inr_rate": rate,
        "total_inr": total_inr,
    }


def format_live_usage_cost(totals, usd_inr_rate=None, minutes=None):
    c = calculate_live_usage_cost(totals, usd_inr_rate=usd_inr_rate)
    line = (
        f"[USAGE] COST | total=${c['total_usd']:.6f} (INR {c['total_inr']:.4f} @ {c['usd_inr_rate']:.2f}) | "
        f"in_text={c['in_text_tokens']} (${c['in_text_usd']:.6f}) "
        f"in_audio={c['in_audio_tokens']} (${c['in_audio_usd']:.6f}) "
        f"out_text+thoughts={c['out_text_tokens']}+{c['out_thoughts_tokens']} (${c['out_text_thoughts_usd']:.6f}) "
        f"out_audio={c['out_audio_tokens']} (${c['out_audio_usd']:.6f})"
    )
    if c["in_unsplit_tokens"] or c["out_unsplit_tokens"]:
        line += (f" unsplit_in/out={c['in_unsplit_tokens']}/{c['out_unsplit_tokens']} "
                 f"(${c['in_unsplit_usd'] + c['out_unsplit_usd']:.6f} at audio rate)")
    if c["tool_prompt_tokens"]:
        line += f" tool_prompt={c['tool_prompt_tokens']}"
    if minutes and minutes >= 0.5:
        per_min = c["total_inr"] / minutes
        budget = get_live_cost_budget_inr_per_min()
        line += f" | {minutes:.1f} min, INR {per_min:.2f}/min (budget {budget:.0f})"
        if per_min > budget:
            line += " OVER BUDGET"
    return line


def log_live_voice_conversation(user_text, bot_text, slots):
    import sys
    fn = slots.get('first_name') or '-'
    ln = slots.get('last_name') or '-'
    name_str = f"{fn} {ln}".strip() if ln != '-' else fn
    city_str = slots.get('city') or '-'
    pin_str = slots.get('pincode') or '-'
    doc_str = slots.get('doctor_name') or '-'
    msg_str = slots.get('message') or '-'
    phone_str = slots.get('phone') or '-'
    sub_str = "YES (Submitted to CRM)" if slots.get('is_submitted') else "No"

    sep = "=" * 70
    log_msg = (
        f"\n{sep}\n"
        f"⚡ [VOICE MODE - GEMINI LIVE]\n"
        f"👤 USER : {user_text}\n"
        f"🤖 RIYA : {bot_text}\n"
        f"📋 SLOTS: Name: {name_str} | City: {city_str} | Pincode: {pin_str} | Doctor: {doc_str} | Concern: {msg_str} | Phone: {phone_str} | Submitted: {sub_str}\n"
        f"{sep}\n"
    )
    try:
        print(log_msg, flush=True)
    except Exception:
        try:
            sys.stdout.buffer.write(log_msg.encode('utf-8', errors='replace') + b'\n')
            sys.stdout.buffer.flush()
        except Exception:
            pass

def append_to_live_log(msg):
    pass

def sanitize_gemini_history(history, max_turns=12):
    if not isinstance(history, list):
        return []
    sliced = history[-max_turns:] if len(history) > max_turns else history
    sanitized = []
    current_role = None
    current_parts = []
    
    for turn in sliced:
        r = 'model' if turn.get('role') == 'model' else 'user'
        t = turn.get('parts', [{}])[0].get('text', "")
        if not t:
            continue
        if r == current_role:
            current_parts.append(t)
        else:
            if current_role is not None:
                sanitized.append({"role": current_role, "parts": [{"text": " \n ".join(current_parts)}]})
            current_role = r
            current_parts = [t]
            
    if current_role is not None:
        sanitized.append({"role": current_role, "parts": [{"text": " \n ".join(current_parts)}]})
        
    if sanitized and sanitized[0]["role"] == 'model':
        sanitized.insert(0, {"role": "user", "parts": [{"text": "Hello"}]})
        
    return sanitized

def get_gemini_api_key():
    key = os.getenv("GEMINI_API_KEY_NEW") or os.getenv("GEMINI_API_KEY", "")
    return key.strip()

class GeminiClient:
    def __init__(self, session, send_json_callback, transcribe_bot_audio_callback):
        self.session = session
        self.send_json = send_json_callback
        self.transcribe_bot_audio = transcribe_bot_audio_callback
        
        api_key = get_gemini_api_key()
        self.gemini_ws_url = f"wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={api_key}"

    async def connect_and_loop(self, system_prompt):
        while self.session.is_client_connected:
            recv_task = None
            resumption_config = {}
            try:
                api_key = get_gemini_api_key()
                ws_url = f"wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={api_key}"
                live_model = get_live_model_name()
                print(f"[INFO] Connecting to Native Gemini Live API ({live_model})...")
                async with websockets.connect(ws_url) as ws:
                    self.session.gemini_ws = ws
                    print(f"[INFO] Connected to Native Gemini Live API (v1beta) - Model: {live_model}")
                    
                    self.session.setup_complete_event.clear()
                    self.session.cancelled_tool_call_ids = set()
                    self.session.live_tool_rounds = 0
                    
                    # Session Resumption: Seamlessly preserve conversation context across reconnects
                    resumption_config = {}
                    # latest_client_history is cleared after every turn, so it must not gate resumption.
                    # The handle lives on this browser connection's Session and is reset when a new call starts.
                    resumption_handle = getattr(self.session, 'gemini_resumption_handle', None)
                    if resumption_handle:
                        print(f"[INFO] Resuming Gemini Live Session with handle: {resumption_handle[:20]}...")
                        resumption_config = {"handle": resumption_handle}
                    else:
                        self.session.gemini_resumption_handle = None

                    live_system_prompt = system_prompt
                    active_mem = []
                    if self.session.user_name:
                        active_mem.append(f"- CURRENT CONFIRMED PATIENT NAME: {self.session.user_name}")
                    if getattr(self.session, "user_profession", ""):
                        active_mem.append(f"- CURRENT CONFIRMED PATIENT PROFESSION: {self.session.user_profession}")
                    if self.session.booking_slots.get("country"):
                        active_mem.append(f"- CURRENT CONFIRMED PATIENT COUNTRY: {self.session.booking_slots.get('country')} ({self.session.booking_slots.get('country_code') or ''})")
                    if self.session.booking_slots.get("city"):
                        active_mem.append(f"- CURRENT CONFIRMED PATIENT CITY: {self.session.booking_slots.get('city')}")
                    if self.session.booking_slots.get("pincode"):
                        active_mem.append(f"- CURRENT CONFIRMED AREA PINCODE: {self.session.booking_slots.get('pincode')}")
                    if self.session.booking_slots.get("doctor_name"):
                        active_mem.append(f"- CURRENT CONFIRMED DOCTOR: {self.session.booking_slots.get('doctor_name')}")
                    if self.session.user_concern:
                        active_mem.append(f"- CURRENT CONFIRMED DENTAL CONCERN: {self.session.user_concern}")
                    if self.session.booking_slots.get("phone"):
                        active_mem.append(f"- CURRENT CONFIRMED PHONE: {self.session.booking_slots.get('phone')}")
                    if getattr(self.session, 'recommended_dentists', None):
                        from voice_agent.services.dentist_service import format_dentist_recommendation_prompt
                        active_mem.append(format_dentist_recommendation_prompt(
                            self.session.recommended_dentists,
                            self.session.booking_slots.get("pincode", ""),
                            getattr(self.session, "dentist_page_offset", 0)
                        ))
                    active_mem.append("- COMPLETE BUT SHORT SENTENCES: Every response must consist of full, well-formed sentences and must never be cut off mid-sentence (e.g. '. કૃપા કરીને તમારો—'). Keep each spoken reply short: 1-3 sentences with at most ONE question. Only the final review summary may be longer.")
                    if self.session.booking_slots.get("is_submitted"):
                        active_mem.append("- APPOINTMENT ALREADY SUBMITTED: Do NOT re-ask for booking details.")

                    # Language guidance
                    active_mem.append(f"Reply language so far: {self.session.current_language or 'en-IN'}. {VOICE_LANGUAGE_RULE}")
                    if self._remembered_country_rule():
                        active_mem.append("- " + self._remembered_country_rule())
                    recap = getattr(self.session, "resume_recap", "")
                    start_recap = "" if recap else self._conversation_start_recap()
                    if recap:
                        active_mem.append(
                            "- RECONNECTED CALL: the patient closed and reopened the call. Recap of the chat before that "
                            "(take the patient's name and dental concern from it and NEVER ask for them again; continue "
                            "from where it stopped; answer the patient's questions normally):\n" + recap)
                    elif start_recap:
                        # Fresh Live session mid-call (connection reset without a resumption handle)
                        active_mem.append("- START OF THIS CALL (use the name and concern from it; never ask again):\n"
                                          + start_recap)

                    # Sequential step-by-step appointment flow enforcement (STRICT ONE QUESTION AT A TIME)
                    if self.session.consultation_declined and not self.session.booking_slots.get("is_submitted"):
                        active_mem.append("- The patient declined booking. Continue with dental questions until they explicitly ask to book again.")
                    elif (not self.session.user_name or not self.session.user_concern) and (recap or start_recap) and not self.session.booking_slots.get("country_code"):
                        active_mem.append("- CURRENT SEQUENTIAL STEP: continue from the recap above (name and concern are in it). If the patient had not yet been offered a consultation, offer it; otherwise continue the booking.")
                    elif not self.session.user_name and not (recap or start_recap):
                        active_mem.append("- CURRENT SEQUENTIAL STEP (MANDATORY): Step 1 (Greeting & Patient Name). Ask warmly for their name. DO NOT ask for City, Concern, Doctor, Pincode, or Phone yet!")
                    elif not self.session.user_concern and not (recap or start_recap):
                        active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 1 done -> Step 2 (Dental Concern). Greet {self.session.user_name} by name and ask ONLY what specific dental concern or smile goal they have (do NOT ask them to confirm their name). YOU ARE STRICTLY FORBIDDEN from asking for City, Doctor, Pincode, or Phone!")
                    elif not getattr(self.session, "consultation_agreed", False) and not self.session.booking_slots.get("pincode"):
                        active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 2 confirmed -> Step 2.5 (Consultation Permission Gate). Acknowledge dental concern ({self.session.user_concern}), and ask ONLY: 'Would you like me to help book a consultation appointment with our USD Authorised Smile Designer for this?'. YOU MUST WAIT FOR PATIENT TO SAY YES before asking for Pincode! DO NOT ask about profession, city, or pincode in this turn!")
                    elif not self.session.booking_slots.get("country_code") and not self.session.booking_slots.get("pincode") and not getattr(self.session, "city_confirm_needed", False):
                        active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 3.0 (Country FIRST). Ask ONLY: '{cu.intl_text('ask_country', self._voice_lang())}' NEVER assume India from the patient's language or accent. When they answer, call set_patient_location with the country and speak its 'say_now'. Do NOT ask for pincode yet!")
                    elif cu.is_international(self.session.booking_slots) and not self.session.booking_slots.get("city"):
                        _cc = self.session.booking_slots.get("country_code")
                        prompt = cu.intl_text(self.international_location_prompt(), self._voice_lang(), _cc,
                                              postal=self.session.booking_slots.get("pincode") or "",
                                              city=self.session.intl_city_label)
                        active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): International booking. Ask ONLY: '{prompt}' and pass the answer to set_patient_location.")
                    elif cu.is_international(self.session.booking_slots):
                        if not self.session.booking_slots.get("phone"):
                            active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Say: '{cu.intl_text('ask_phone', self._voice_lang(), self.session.booking_slots.get('country_code'))}' When they say it, call prepare_review_summary.")
                        elif not self.session.booking_slots.get("is_submitted"):
                            active_mem.append("- CURRENT SEQUENTIAL STEP (MANDATORY): Call prepare_review_summary for the international booking review.")
                    elif not self.session.booking_slots.get("pincode") and not getattr(self.session, "city_confirm_needed", False):
                        active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 3 (6-Digit Area Pincode FIRST). Ask ONLY for their 6-digit area pincode ('To help find your nearest USD Authorised Smile Designer, could you please tell me your 6-digit area pincode?'). YOU ARE STRICTLY FORBIDDEN from asking for city, doctor, or phone in this turn! DO NOT ask about profession!")
                    elif getattr(self.session, "city_confirm_needed", False) or (getattr(self.session, "pending_pincode", None) and not getattr(self.session, "city_pincode_locked", False)):
                        p_pin = getattr(self.session, "pending_pincode", "") or self.session.booking_slots.get("pincode", "")
                        p_cit = getattr(self.session, "pending_display_city", "") or getattr(self.session, "pending_city", "") or self.session.booking_slots.get("city", "")
                        if getattr(self.session, "asking_for_field", None) == "city_confirmation":
                            # Reconnect after the area question was already asked: asking it again started the loop
                            active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 3.5 done. You ALREADY asked whether the patient lives in {p_cit} (pincode {p_pin}) - NEVER ask that again. If the patient says yes / anything but 'wrong', call find_nearest_dentists with pincode {p_pin} and tell the doctors it returns. Only if they say the area is wrong, ask for their correct 6-digit pincode.")
                        else:
                            active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 3.5 (Confirm City from Pincode ONLY). Pincode {p_pin} is located in {p_cit} area. Ask ONLY this one single question to confirm if they reside in {p_cit} area: 'Based on your pincode {p_pin}, you reside in {p_cit} area, right?'. 🚨 ABSOLUTE PROHIBITION: DO NOT recommend doctors, DO NOT ask doctor guidance, and DO NOT ask for phone number! Output ONLY this single question and wait for the patient to say yes/right!")
                    elif getattr(self.session, "is_travel_booking_turn", False) or (getattr(self.session, "travel_destination_city", None) and not self.session.booking_slots.get("doctor_name")):
                        t_dest = getattr(self.session, "travel_destination_city", "") or self.session.booking_slots.get("clinic_city", "")
                        r_cit = self.session.booking_slots.get("city", "")
                        r_pin = self.session.booking_slots.get("pincode", "")
                        active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Travel Booking in {t_dest}. Patient resides in {r_cit} ({r_pin}) and wants appointment in {t_dest}. DO NOT change residence city or pincode! DO NOT ask for a pincode in {t_dest}! Recommend the 3 nearest dentists in {t_dest} closest to their arrival route.")
                    elif getattr(self.session, "consultation_declined", False):
                        active_mem.append("- CONSULTATION DECLINED: Patient previously declined consultation or appointment booking. Converse purely as a helpful smile consultant answering their dental/treatment questions. DO NOT push appointment booking or ask for doctor/phone!")
                    elif not self.session.booking_slots.get("doctor_name") and not getattr(self.session, "doctor_guidance_asked", False):
                        if getattr(self.session, "recommended_dentists_spoken", False):
                            active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 4 (Doctor Choice Follow-up). The 3 nearest dentist names for pincode {self.session.booking_slots.get('pincode')} have ALREADY been spoken to the patient. 🚨 ABSOLUTE BAN: DO NOT repeat or speak the dentist names again! Ask if they prefer one of those doctors or want clinic team to guide them. If patient says 'no', 'nahi', 'nathi', accept gracefully without asking again!")
                        else:
                            active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 4 (Doctor Guidance ONLY). Call find_nearest_dentists with pincode {self.session.booking_slots.get('pincode')} and speak the 3 nearest dentist names it returns, each with the doctor's clinic city (never names from memory), and ask if they prefer one or want clinic team to guide them. YOU ARE STRICTLY FORBIDDEN from asking for phone number in Step 4! Wait for their doctor response!")
                    elif not self.session.booking_slots.get("phone"):
                        bad_num = getattr(self.session, 'last_invalid_phone_input', '') or ''
                        if bad_num and len(bad_num) != 10:
                            active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 5 (Phone Number ONLY). Patient provided an INVALID phone number ({bad_num}, {len(bad_num)} digits). An Indian mobile number MUST have exactly 10 digits. Tell them: 'You provided {len(bad_num)} digits ({bad_num}). A valid mobile number has 10 digits. Could you please provide your 10-digit mobile number?'. YOU ARE STRICTLY FORBIDDEN from reciting the review summary!")
                        else:
                            active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 5 (Phone Number ONLY). Doctor addressed. Ask ONLY for their 10-digit mobile number so clinic team can contact them ('Could you please provide your 10-digit mobile phone number?'). DO NOT recite review summary yet! DO NOT ask to submit yet! When they say it, call prepare_review_summary.")
                    elif not self.session.booking_slots.get("is_submitted"):
                        active_mem.append(f"- CURRENT SEQUENTIAL STEP (MANDATORY): Step 6 (Review Summary). Call prepare_review_summary and speak its 'say_exactly' text completely (it ends with: 'Please say submit to submit this appointment request to our clinic team, or say cancel to cancel it.').")

                    if cu.is_international(self.session.booking_slots):
                        _cc = self.session.booking_slots.get("country_code")
                        active_mem.append(f"- INTERNATIONAL PHONE RULE: The patient lives in {cu.country_name(_cc)}. Their mobile number has {cu.phone_digits_hint(_cc)} digits without the {cu.dial_code(_cc)} country code. Use prepare_review_summary to check what they say.")
                    else:
                        active_mem.append("- STRICT 10-DIGIT PHONE INTEGRITY: Indian mobile phone numbers have EXACTLY 10 digits AND start with 6, 7, 8 or 9 (e.g. a number starting with 1 or 0 is invalid - ask again). NEVER invent, add, or complete digits to an incomplete phone number (e.g. if the user says 9 digits like '984255299', NEVER add a 10th digit and DO NOT show review summary). If the phone number does not have exactly 10 digits, YOU MUST NOT recite the review summary under ANY circumstances! Tell the user that their number has fewer or more digits and ask for the complete 10-digit number.")
                    if getattr(self.session, "profession_asked", False) or getattr(self.session, "profession_done", False) or getattr(self.session, "user_profession", "") or getattr(self.session, "consultation_agreed", False) or self.session.booking_slots.get("pincode") or self.session.booking_slots.get("city"):
                        prof_known = bool(getattr(self.session, "profession_done", False) or getattr(self.session, "user_profession", ""))
                        active_mem.append("- PROFESSION INQUIRY FORBIDDEN DURING BOOKING: Do NOT ask 'what is your profession?' while the booking is in progress." + ("" if prof_known else " EXCEPTION (mandatory, once): it has never been asked yet, so right after the appointment is submitted or cancelled, or when the patient declines the consultation/appointment, your reply MUST end with ONLY the profession question."))
                    active_mem.append("- ONE QUESTION PER REPLY (ABSOLUTE): Every reply may contain only ONE question. If you need several things, ask the single most important one now and the next one in a later reply. NEVER combine two asks, for example: name confirmation + dental concern, dental concern + consultation offer, pincode/city confirmation + profession or consultation offer, dentist names + phone number. The profession question is always its own reply.")
                    if active_mem:
                        live_system_prompt += f"\n\n=========================================\nACTIVE PATIENT MEMORY (HIGH PRIORITY OVERRIDE):\n" + "\n".join(active_mem) + "\n========================================="
                    live_system_prompt += VOICE_REVIEW_GATEKEEPER_RULE

                    live_voice = os.getenv("GEMINI_VOICE_NAME") or GEMINI_VOICE_NAME or "Achernar"
                    vad_prefix_ms = int(os.getenv("GEMINI_VAD_PREFIX_PADDING_MS", "500"))
                    vad_silence_ms = int(os.getenv("GEMINI_VAD_SILENCE_MS", "900"))
                    # All 11 supported Indian languages (keeps transcription away from Korean/Portuguese/etc.);
                    # the patient's language, once known (e.g. on a reconnect), goes first
                    input_lang_codes = [c.strip() for c in os.getenv(
                        "GEMINI_INPUT_LANGUAGE_CODES",
                        "en-IN,hi-IN,gu-IN,mr-IN,bn-IN,ta-IN,te-IN,kn-IN,ml-IN,pa-IN,or-IN").split(",") if c.strip()]
                    known_lang = getattr(self.session, "current_language", None)
                    if known_lang in input_lang_codes and getattr(self.session, "is_language_established", False):
                        input_lang_codes.remove(known_lang)
                        input_lang_codes.insert(0, known_lang)
                    trigger_tokens = int(os.getenv("GEMINI_LIVE_CONTEXT_TRIGGER_TOKENS", str(LIVE_CONTEXT_TRIGGER_TOKENS)))
                    target_tokens = int(os.getenv("GEMINI_LIVE_CONTEXT_TARGET_TOKENS", str(LIVE_CONTEXT_TARGET_TOKENS)))
                    setup_message = {
                        "setup": {
                            "model": live_model,
                            "generationConfig": {
                                "responseModalities": ["AUDIO"],
                                # Lower temperature keeps a reply from degenerating into a loop ("Dr. Dr. Pagisha ...");
                                # 2048 is needed: 1024 cut the Gujarati review summary off before "submit"
                                "temperature": 0.6,
                                "maxOutputTokens": 2048,
                                "speechConfig": {
                                    "voiceConfig": {
                                        "prebuiltVoiceConfig": {
                                            "voiceName": live_voice
                                        }
                                    }
                                }
                            },
                            "realtimeInputConfig": {
                                "automaticActivityDetection": {
                                    "disabled": False,
                                    "prefixPaddingMs": vad_prefix_ms,
                                    "silenceDurationMs": vad_silence_ms
                                }
                            },
                            # Live-only declarations add behavior=BLOCKING and compact descriptions.
                            "tools": [{"functionDeclarations": _live_tool_declarations()}],
                            "sessionResumption": resumption_config,
                            # Gemini Live re-bills the whole context every turn; trim older raw turns once past triggerTokens.
                            "contextWindowCompression": {
                                "triggerTokens": trigger_tokens,
                                "slidingWindow": {"targetTokens": target_tokens}
                            },
                            "outputAudioTranscription": {},
                            # Language hints: with auto-detection the patient's Hindi/Gujarati was transcribed as
                            # Korean/Portuguese/Spanish, so the backend never read the name or concern
                            "inputAudioTranscription": {"languageCodes": input_lang_codes} if input_lang_codes else {},
                            "systemInstruction": {"parts": [{"text": live_system_prompt}]}
                        }
                    }
                    await ws.send(json.dumps(setup_message))
                    self.session.initial_greeting_sent = False
                    
                    # Start the receive loop task
                    recv_task = asyncio.create_task(self.gemini_recv_loop(ws))
                    
                    # Await setupComplete frame from Gemini Live with a timeout
                    try:
                        await asyncio.wait_for(self.session.setup_complete_event.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        print("[WARN] Timeout waiting for Gemini Live setupComplete!")
                    
                    # If this is a fresh connection with prior history, seed the context
                    if not resumption_handle and self.session.latest_client_history:
                        history_to_inject = sanitize_gemini_history(self.session.latest_client_history)
                        await ws.send(json.dumps({
                            "clientContent": {
                                "turns": history_to_inject,
                                "turnComplete": False
                            }
                        }))
                        self.session.initial_greeting_sent = True
                    
                    # Await the receive loop to finish cleanly when connection closes or GoAway occurs
                    await recv_task
                        
            except ConnectionClosed as e:
                print(f"[INFO] Gemini Live WS Connection closed: {e}")
            except Exception as e:
                print(f"[ERROR] Gemini Live WS Error: {e}")
            finally:
                self.session.gemini_ws = None
                if recv_task and not recv_task.done():
                    recv_task.cancel()
                # A stale/expired handle makes setup fail; drop it so the next attempt starts a fresh session
                if resumption_config and not self.session.setup_complete_event.is_set():
                    print("[WARN] Gemini Live resumption failed before setupComplete. Discarding handle.")
                    self.session.gemini_resumption_handle = None
                    
            if not self.session.is_client_connected:
                break
                
            print("[INFO] Gemini Live connection reset. Automatically reconnecting & resuming session...")
            ios_debug_log(self.session, "srv_gemini_reconnect")
            await asyncio.sleep(0.3)

    async def sync_slots_to_gemini(self, force=False):
        """The ACTIVE PATIENT MEMORY in the setup prompt is built once per connection, so mid-call Gemini never saw
        server-confirmed details (it recited Surat while the pincode said Rajkot). Push the current booking slots as
        silent context (turnComplete=False never triggers or interrupts a reply). Only sent when something changed."""
        ws = self.session.gemini_ws
        if not ws:
            return
        bs = self.session.booking_slots

        def _val(v, missing="not given yet"):
            v = str(v or "").strip()
            return v if v and v.lower() not in ["none", "null", "-", "--"] else missing

        confirmed = getattr(self.session, "last_review_summary_slots", None) or getattr(self.session, "last_consumed_summary_slots", None) or {}
        from voice_agent.services.dentist_service import get_doctor_city
        docs = getattr(self.session, "recommended_dentists", None) or []
        docs_txt = ", ".join(
            f"{d.get('name')} ({get_doctor_city(d) or d.get('city') or '?'})" for d in docs if d.get("name")
        )
        name_val = _val(confirmed.get("user_name") or self.session.user_name, "not given yet (use what you heard the patient say)")
        prof_val = _val(getattr(self.session, "user_profession", ""), "not shared yet")
        country_code = bs.get("country_code") or getattr(self.session, "remembered_country_code", "") or ""
        country_val = bs.get("country") or (cu.country_name(country_code) if country_code else "") or "not asked yet (ask country before any pincode)"
        pending_city_str = ""
        if getattr(self.session, "pending_city", None):
            p_disp = str(getattr(self.session, "pending_display_city", "") or getattr(self.session, "pending_city", ""))
            pending_city_str = f"{p_disp} (area question asked - do NOT re-ask; on yes call find_nearest_dentists with pincode)"
        city_val = _val(bs.get("city"), pending_city_str or "not given yet")
        pin_val = _val(bs.get("pincode") or getattr(self.session, "pending_pincode", ""))
        doc_val = _val(bs.get("doctor_name"), "none confirmed by a tool yet (keep the doctor the patient chose in the recent turns, if any)")
        concern_val = _val(confirmed.get("user_concern") or self.session.user_concern or bs.get("message"), "not given yet (use what you heard the patient say)")
        phone_val = _val(bs.get("phone")) if booking_phone_ok(bs.get("phone"), bs) else "not given yet"

        summary = (
            "[STATE UPDATE - do not read aloud] "
            # Only what the call used so far: a bare "Language: gu-IN" read like an order and held Riya in the old
            # language for a turn after the patient switched
            f"Language so far: {self._voice_lang()} (always reply in the language of the patient's LATEST sentence; "
            f"if they just switched, switch now) | "
            f"Name: {name_val} | "
            f"Profession: {prof_val} | "
            f"Country: {country_val} | "
            f"City: {city_val} | "
            f"Pincode: {pin_val} | "
            f"Doctor: {doc_val} | "
            f"Concern: {concern_val} | "
            f"Phone: {phone_val} | "
            f"Submitted: {'yes' if bs.get('is_submitted') else 'no'}"
        )
        if docs_txt:
            summary += f" | Nearest doctors: {docs_txt}"
        if getattr(self.session, "profession_done", False) or getattr(self.session, "user_profession", ""):
            summary += " | Profession asked: yes (do not re-ask)."
        else:
            from voice_agent.ai.conversation_manager import profession_question_text
            summary += (
                " | Profession asked: no (ask ONLY after submit/cancel or decline: "
                f"'{profession_question_text(self._voice_lang())}')."
            )
        if self.session.pending_intl_city and not bs.get("city"):
            summary += f" | Pending city confirmation: {self.session.pending_intl_city} for postal {bs['pincode']}. {LIVE_CITY_CONFIRMATION}"
        elif self.session.intl_city_options and not bs.get("city"):
            summary += f" | Postal {bs['pincode']} covers multiple places; pass patient's city to set_patient_location."
        if self.session.asking_for_field == "phone":
            summary += " | Current step: waiting for mobile number."
        if self.session.consultation_declined and not bs.get("is_submitted"):
            summary += " | Booking declined: answer dental questions until patient explicitly asks to book again."
        if self._remembered_country_rule():
            summary += " | " + self._remembered_country_rule()
        start = self._conversation_start_recap()
        if start:
            label = ("Recap before the reconnect" if getattr(self.session, "resume_recap", "") else
                     "Call start in your own words (you heard the patient's audio; take the name and concern from "
                     "here when the fields above say 'not given yet', never from speech-to-text captions)")
            summary += f" | {label}:\n" + start
        # Every copy of the note stays in the context and is re-billed on every model call, so after a turn it is
        # sent only when a booking fact changed that no tool told Riya about this turn (a tool's own response
        # already carries what it changed). force: on (re)connect and before the context trim, always the full note.
        facts = (name_val, concern_val, prof_val, country_val, city_val, pin_val, doc_val, phone_val,
                 bool(bs.get("is_submitted")), bool(self.session.consultation_declined),
                 str(self.session.pending_intl_city or ""), str(getattr(self.session, "pending_city", "") or ""))
        tool_turn = getattr(self.session, "note_turn_had_tool", False)
        self.session.note_turn_had_tool = False
        if not force:
            changed = facts != getattr(self.session, "last_synced_note_facts", None)
            if tool_turn or not changed or summary == getattr(self.session, "last_synced_slot_summary", None):
                if tool_turn:
                    self.session.last_synced_note_facts = facts
                return
        try:
            await ws.send(json.dumps({
                "clientContent": {
                    "turns": [{"role": "user", "parts": [{"text": summary}]}],
                    "turnComplete": False
                }
            }))
            self.session.last_synced_slot_summary = summary
            self.session.last_synced_note_facts = facts
            print(f"[USAGE] memory note sent{' (full, forced)' if force else ''}: {len(summary)} chars")
        except Exception as e:
            print(f"[WARN] Failed to sync slots to Gemini Live: {e}")

    def begin_residence_change(self, pin_val, canonical_city, display_city, sub_area):
        """A NEW pincode (different from the booked one) means the patient is moving residence: the city must be
        re-confirmed from that pincode before dentists are listed, and after the "yes" both city and pincode change.
        Returns True when it paused the flow for that confirmation."""
        booked_pin = re.sub(r"\D", "", str(self.session.booking_slots.get("pincode") or ""))
        pin_val = re.sub(r"\D", "", str(pin_val or ""))
        if not booked_pin or booked_pin == pin_val:
            return False
        self.session.pending_pincode = pin_val
        self.session.pending_city = canonical_city
        self.session.pending_display_city = display_city
        self.session.pending_area = sub_area
        self.session.city_confirm_needed = True
        self.session.asking_for_field = "city_confirmation"
        self.session.city_pincode_locked = False
        self.session.recommended_dentists = []
        print(f"[CITY-CHANGE] New pincode {pin_val} (was {booked_pin}) -> confirming city '{display_city}'")
        return True

    # ---------------------------------------------------------------------------------------------
    # Nearest-dentist step for voice mode. Chat mode builds the dentist reply on the server
    # (format_dentists_speech_text: road-distance order + each doctor's clinic city); voice mode
    # left the wording - and whether to fetch at all - to Gemini, which skipped the list after the
    # city confirmation, dropped the doctors' cities, or named doctors that were never fetched.
    # These helpers give Gemini the same server-built sentence chat mode sends.
    # ---------------------------------------------------------------------------------------------
    def _conversation_start_recap(self):
        """Start of the call (name, concern) for the memory note; the reopen recap when the call was reopened.

        Only Riya's own replies are used: Gemini heard the patient's audio and repeated the name and the problem in
        its own words ("Nice to meet you, Nikhil!", "...अक्ल दाढ़ की समस्या..."), while the patient's speech-to-text
        caption is often wrong ("haben wir eineKills hier? Mein Name"). The memory note is re-sent before the context
        window drops the oldest turns, so after that trim this is how Riya still knows them.
        Only added once 4 turns exist, so the note doesn't change (and get re-sent) on every early turn."""
        recap = getattr(self.session, "resume_recap", "")
        if recap:
            return recap
        turns = [(r, " ".join(str(t).split())) for r, t in (getattr(self.session, "transcript_history", None) or [])]
        if len(turns) < 4:
            return ""
        head = turns[:8]
        riya = [t for r, t in head if r == "model" and t]
        if head[0][0] == "model":
            riya = riya[1:]  # the greeting, said before the patient spoke
        return "\n".join(f"Riya: {t[:220]}" for t in riya[:3])

    def _remembered_country_rule(self):
        """Riya-only reminder of the patient's country (never sent to the CRM). Without it, a postal code said after
        a decline ('6011' from a New Zealand patient) was treated as an Indian pincode and doctors were invented."""
        code = self.session.booking_slots.get("country_code") or getattr(self.session, "remembered_country_code", "")
        if not cu.is_international(code):
            return ""
        name = cu.country_name(code)
        return (f"PATIENT COUNTRY (remember for the whole call, also after a decline): {name}. Any postal code or "
                f"pincode the patient says is a {name} postal code, never an Indian pincode: pass it to "
                f"set_patient_location. Never call find_nearest_dentists and never name doctors for it.")

    def _voice_lang(self):
        return getattr(self.session, "current_language", None) or "en-IN"

    @staticmethod
    def _plain_words(text):
        # str.split, not \w: Devanagari/Gujarati vowel signs are not word characters and would split the words
        return {w.strip(".,!?।:;\"'()[]—-") for w in str(text or "").casefold().split()} - {""}

    def _patient_said_a_sentence(self, patient_text):
        name_words = set((self.session.user_name or "").casefold().split())
        content = {w for w in self._plain_words(patient_text) if any(c.isalpha() for c in w)}
        return len(content - ACKNOWLEDGEMENT_WORDS - name_words) >= 2

    def _track_reply_language(self, text, patient_text):
        """Follow the language Riya actually spoke (from her reply transcript), so the booking scripts the backend
        sends next use it too. Replaces a set_reply_language call on every switch (an extra, slow model round).
        Only after a real sentence from the patient: a name, number or 'haan' alone never changes the language."""
        if not self._patient_said_a_sentence(patient_text):
            return
        letters = [c for c in str(text or "") if c.isalpha()]
        if len(letters) < 8:
            return
        counts = {}
        for c in letters:
            lang = "en" if c.isascii() else next((code for code, lo, hi in REPLY_SCRIPT_LANGUAGES if lo <= c <= hi), None)
            if lang:
                counts[lang] = counts.get(lang, 0) + 1
        if not counts:
            return
        lang, count = max(counts.items(), key=lambda item: item[1])
        if count < 0.6 * len(letters):
            return
        words = self._plain_words(text)
        if lang == "hi" and (self._voice_lang() == "mr-IN" or words & MARATHI_MARKERS):
            lang = "mr"
        if lang == "en" and len(words & ENGLISH_FUNCTION_WORDS) < 2:
            return
        new = f"{lang}-IN"
        current = self._voice_lang()
        if new != current:
            print(f"[LANG] {current} -> {new} (from Riya's reply)")
            self.session.current_language = new
            self.session.is_language_established = True

    def _track_patient_language(self, patient_text):
        """Follow the language of the patient's own sentence. Tracking only Riya's reply locked a call in its first
        switch: once she answered in Gujarati, the memory note kept saying Gujarati and the booking scripts came in
        Gujarati, so plain Hindi ("मैं अभी भारत में रहता हूं") never switched it back.
        Guards: a real sentence only (no name / number / 'haan'); Hindi needs 2+ Hindi-only grammar words and no
        Gujarati word or letter (the captioner writes Gujarati speech in Devanagari); English needs 3+ English
        function words; Marathi and other mixed captions are left to Riya's reply tracking."""
        if not self._patient_said_a_sentence(patient_text):
            return
        text = str(patient_text or "")
        letters = [c for c in text if c.isalpha()]
        if len(letters) < 6:
            return
        words = self._plain_words(text)
        gujarati = sum("઀" <= c <= "૿" for c in letters)
        devanagari = sum("ऀ" <= c <= "ॿ" for c in letters)
        latin = sum(c.isascii() for c in letters)
        new = None
        if gujarati >= 0.6 * len(letters) or (devanagari >= 0.6 * len(letters) and words & GUJARATI_MARKERS):
            new = "gu"
        elif devanagari >= 0.6 * len(letters) and not gujarati and not words & MARATHI_MARKERS:
            if len(words & HINDI_MARKERS) >= 2:
                new = "hi"
        elif latin >= 0.8 * len(letters) and len(words & ENGLISH_FUNCTION_WORDS) >= 3:
            new = "en"
        current = self._voice_lang()
        if new and f"{new}-IN" != current:
            print(f"[LANG] {current} -> {new}-IN (patient's sentence): {text!r}")
            self.session.current_language = f"{new}-IN"
            self.session.is_language_established = True

    def set_reply_language(self, args):
        code = args.get("language")
        phrase = str(args.get("spoken_phrase") or "").casefold().strip(" .,!?:;।")
        cue = str(args.get("language_cue") or "").casefold().strip(" .,!?:;।")
        if not isinstance(code, str) or code not in VOICE_LANGUAGE_NAMES or not cue:
            print(f"[LANG] switch to {code} rejected (no language cue): {phrase!r}")
            return {"reply_language": self._voice_lang()}
        words = {word.strip(".,!?।") for word in phrase.split()}
        acknowledgements = ACKNOWLEDGEMENT_WORDS
        name_words = set((self.session.user_name or "").casefold().split())
        content_words = {w for w in words if any(c.isalpha() for c in w)} - acknowledgements - name_words
        # The cue is often quoted in another script than the phrase ('mera naam' for 'मेरा नाम'); that rejected
        # real switches and the call stayed in the old language. Then the phrase itself must carry 2+ real words.
        cue_found = cue in phrase
        meaningful = (
            len(words) > 1 and any(c.isalpha() for c in cue)
            and (cue_found or len(content_words) >= 2)
            and not words <= acknowledgements
            and phrase != (self.session.user_name or "").casefold()
        )
        explicit = cue in VOICE_LANGUAGE_NAMES[code] and cue_found
        current = self._voice_lang()
        # Gujarati speakers mix in Hindi words ("ek kaam karo na ... maro pincode"); Gemini then hears Hindi and the
        # call stayed in Hindi for good. Keep Gujarati while the phrase still has Gujarati markers.
        if (code == "hi" and current == "gu-IN" and not explicit
                and (words & GUJARATI_MARKERS or any("઀" <= c <= "૿" for c in phrase))):
            print(f"[LANG] kept gu-IN (Gujarati markers in a 'hi' switch): {phrase!r}")
            return {"reply_language": current, "note": "Phrase has Gujarati words; keep replying in Gujarati."}
        if meaningful or explicit:
            self.session.current_language = f"{code}-IN"
            self.session.is_language_established = True
            print(f"[LANG] {current} -> {code}-IN (cue {cue!r}): {phrase!r}")
        else:
            print(f"[LANG] switch to {code} ignored (not a meaningful phrase): {phrase!r}")
        return {"reply_language": self._voice_lang()}

    @staticmethod
    def _dentist_entries(dentists):
        from voice_agent.services.dentist_service import get_doctor_city
        return [
            {
                "name": d.get("name"),
                "clinic_name": d.get("clinic_name"),
                "clinic_city": get_doctor_city(d) or d.get("city") or "",
                "pincode": d.get("pincode"),
                "address": d.get("address") or "",
            }
            for d in dentists
        ]

    def _dentist_speech(self, dentists, pin_val, offset_val=0, user_city=None, is_update=False, after_city_confirm=False):
        from voice_agent.services.dentist_service import format_dentists_speech_text
        return format_dentists_speech_text(
            dentists, pin_val, self._voice_lang(),
            is_more=offset_val > 0, is_update=is_update,
            user_city=user_city or self.session.booking_slots.get("city"),
            after_city_confirm=after_city_confirm,
        )

    def _mark_dentists_recommended(self, dentists, pin_val, offset_val):
        self.session.recommended_dentists = dentists
        self.session.recommended_dentists_spoken = True
        self.session.doctor_guidance_asked = True
        self.session.dentist_page_offset = offset_val
        self.session.last_recommended_pincode = pin_val
        self.session.pending_dentists = None

    def _lock_pending_city(self, pin_val=None):
        """The patient confirmed the area detected from their pincode: make it the booking city."""
        pin_val = pin_val or getattr(self.session, "pending_pincode", None) or self.session.booking_slots.get("pincode")
        if getattr(self.session, "pending_city", None):
            self.session.booking_slots["city"] = self.session.pending_city
        if pin_val:
            self.session.booking_slots["pincode"] = pin_val
        if getattr(self.session, "pending_area", None):
            self.session.booking_slots["area"] = self.session.pending_area
        self.session.city_pincode_locked = True
        self.session.city_manually_confirmed = True
        self.session.city_confirm_needed = False
        self.session.pending_city = None
        self.session.pending_display_city = None
        self.session.pending_area = None
        self.session.pending_pincode = None
        self.session.city_confirm_turn_id = None
        self.session.asking_for_field = "doctor_selection"

    def _dentist_success_result(self, dentists, total_count, next_offset, pin_val, offset_val, speech):
        result = {
            "status": "success",
            "pincode": pin_val,
            "city": self.session.booking_slots.get("city") or "",
            "offset": offset_val,
            "next_offset": next_offset,
            "total_found": total_count,
            "dentists": self._dentist_entries(dentists),
        }
        if speech:
            result["say_exactly"] = speech
            result["instruction"] = (
                "Your reply MUST be the 'say_exactly' text, word for word. It already lists the nearest doctors "
                "(sorted by road distance) together with each doctor's clinic city. Do NOT change, reorder, add or "
                "drop any doctor name or city, and do NOT add another question. If the patient is speaking a "
                "different language, translate it faithfully but keep every doctor name and city. "
                "Do NOT ask for the phone number in this reply."
            )
        else:
            result["instruction"] = (
                "Speak all doctor names from 'dentists' together with their clinic_city, then ask ONLY whether they "
                "want one of these doctors or should our team guide them. Do NOT ask for the phone number in this reply."
            )
        return result

    # Words for "pincode" in the languages Riya speaks (used to know Riya actually asked for it)
    PINCODE_WORDS = ("pincode", "pin code", "postal code", "postcode", "zip code", "પિનકોડ", "પિન કોડ", "पिनकोड", "पिन कोड", "পিনকোড",
                     "பின்கோட்", "పిన్‌కోడ్", "పిన్ కోడ్", "ಪಿನ್‌ಕೋಡ್", "ಪಿನ್ ಕೋಡ್", "പിൻകോഡ്", "ਪਿਨਕੋਡ", "ପିନକୋଡ୍")

    @staticmethod
    def _ascii_digits(text):
        """Gujarati/Devanagari/other Indic digits -> 0-9, so '૩૮૦૦૦૧' / '३८०००१' match '380001'."""
        import unicodedata
        return "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in str(text or ""))

    def _user_said_pincode(self, pin_val):
        """True when the patient's own words (this turn or an earlier one) contain this pincode."""
        texts = [getattr(self.session, "current_user_transcription", "") or "",
                 getattr(self.session, "latest_typed_user_text", "") or ""]
        texts += [t for role, t in (getattr(self.session, "transcript_history", None) or [])[-12:] if role == "user"]
        for t in texts:
            t = self._ascii_digits(t)
            if pin_val in t or pin_val in re.sub(r"\D", "", t):
                return True
        return False

    def track_pincode_request(self, bot_text):
        """Remember that Riya asked the patient for their pincode (a question without a 6-digit number in it)."""
        if not bot_text or self.session.booking_slots.get("country_code") != "IN":
            return
        low = bot_text.lower()
        if any(w in low for w in self.PINCODE_WORDS) and not re.search(r"\d{6}", self._ascii_digits(bot_text)):
            self.session.pincode_asked_by_bot = True

    def _hold_audio_until_country_check(self):
        session = self.session
        return not session.consultation_declined and not session.booking_slots.get("country_code") and (
            session.consultation_offered or session.consultation_agreed or session.asking_for_field == "country"
            or consultation_requested_in_text(session.current_user_transcription)
            or consultation_requested_in_text(self._typed_turn_text())
        )

    def _track_consultation_offer(self, text):
        if not self.session.consultation_declined and not self.session.booking_slots.get("country_code") and re.search(
            r"book.{0,55}(?:appointment|consultation)|(?:appointment|consultation).{0,55}book|"
            r"(?:अपॉ?इंटमेंट|कंसल्टेशन).{0,35}बुक|(?:અપૉઇન્ટમેન્ટ|અપોઇન્ટમેન્ટ|કન્સલ્ટેશન).{0,35}બુક",
            text, re.IGNORECASE,
        ):
            self.session.consultation_offered = True

    def _ask_country(self):
        self.session.asking_for_field = "country"
        self.session.voice_country_question_turn = self.session.current_voice_turn_id
        return {
            "status": "country_required",
            "say_now": cu.intl_text("ask_country", self._voice_lang()),
            "message": "Say only 'say_now'. Wait for the country answer, then call set_patient_location with that country.",
        }

    def _track_live_decline(self, *, allow_short=False):
        session = self.session
        if not session.booking_slots.get("is_submitted") and consultation_declined_in_text(
            session.current_user_transcription,
            allow_short=allow_short and session.consultation_offered and not session.consultation_agreed,
        ):
            session.decline_consultation()

    async def _flush_live_audio(self):
        buffer = self.session.live_pcm_buffer
        # Each message carries at most one second of 24 kHz, 16-bit mono audio.
        while len(buffer) >= 2:
            size = min(48000, len(buffer) - len(buffer) % 2)
            await self.send_json({
                "type": "audio_chunk",
                "audioBase64": wrap_pcm_to_wav_base64(buffer[:size], 24000),
                "index": self.session.chunk_index,
            })
            del buffer[:size]
            ios_debug_log(self.session, "srv_audio_out", i=self.session.chunk_index, ms=size // 48)
            self.session.chunk_index += 1

    PHONE_UNHEARD_11 = {
        "gu": "માફ કરશો, મને તમારો મોબાઇલ નંબર બરાબર સંભળાયો નહીં. શું તમે તમારો 10 અંકનો મોબાઇલ નંબર ફરીથી ધીમેથી જણાવશો?",
        "hi": "माफ़ कीजिए, मुझे आपका मोबाइल नंबर ठीक से सुनाई नहीं दिया। क्या आप अपना 10 अंकों का मोबाइल नंबर फिर से धीरे-धीरे बताएंगे?",
        "mr": "माफ करा, मला तुमचा मोबाइल नंबर नीट ऐकू आला नाही. तुमचा 10 अंकी मोबाइल नंबर पुन्हा हळू सांगाल का?",
        "en": "Sorry, I could not hear your mobile number clearly. Could you please say your 10-digit mobile number again, slowly?",
    }

    PHONE_NOT_10 = {
        "gu": "માફ કરશો, તમે જણાવેલા નંબરમાં બરાબર 10 અંક નથી. કૃપા કરીને તમારો 10 અંકનો મોબાઇલ નંબર ફરીથી જણાવશો?",
        "hi": "माफ़ कीजिए, आपके बताए नंबर में पूरे 10 अंक नहीं हैं। कृपया अपना 10 अंकों का मोबाइल नंबर फिर से बताएंगे?",
        "mr": "माफ करा, तुम्ही सांगितलेल्या नंबरमध्ये बरोबर 10 अंक नाहीत. कृपया तुमचा 10 अंकी मोबाइल नंबर पुन्हा सांगाल का?",
        "en": "Sorry, the number you gave does not have exactly 10 digits. Could you please say your 10-digit mobile number again?",
    }

    def _user_turn_texts(self):
        """Everything the patient said in this call (transcript turns + the turn in progress)."""
        said = [t for role, t in (getattr(self.session, "transcript_history", None) or []) if role == "user"]
        for extra in (getattr(self.session, "current_user_transcription", "") or "",
                      getattr(self.session, "latest_typed_user_text", "") or ""):
            if extra and (not said or said[-1] != extra):
                said.append(extra)
        return said

    def _typed_turn_text(self):
        text = self.session.latest_typed_user_text.strip()
        return "" if text.startswith("SYSTEM INSTRUCTION") else text

    def set_patient_location(self, args):
        """Validate the location Gemini heard in the live audio or the patient typed."""
        with self.session.intl_location_lock:
            return self._apply_patient_location(args)

    def _apply_patient_location(self, args):
        session = self.session
        slots = session.booking_slots
        code = slots.get("country_code")
        turn = session.current_voice_turn_id
        location_keys = ("postal_code", "city", "postal_unavailable", "confirmation")
        if (not code and str(args.get("country") or "").strip()
                and any(args.get(k) for k in ("postal_code", "city"))):
            # Country and postal code in one call (the patient said "Spain" and Riya only passed it together with the
            # postal code): save the country, then the postal code - the postal code used to be dropped and asked again
            first = self._apply_patient_location({k: v for k, v in args.items() if k not in location_keys})
            if not cu.is_international(slots.get("country_code")):
                return first
            session.intl_location_handled_turn = None
            session._intl_last_turn = None
            return self._apply_patient_location({k: v for k, v in args.items() if k != "country"})
        if not slots.get("is_submitted"):
            if args.get("decline_booking") is True:
                session.decline_consultation()
            # A postal code / city given after a decline ("add my pincode 6011") continues the booking in the known country
            gave_location = bool(str(args.get("postal_code") or args.get("city") or "").strip())
            reopen = args.get("reopen_requested") is True or (gave_location and cu.is_international(code))
            if session.consultation_declined:
                if not reopen or args.get("decline_booking") is True:
                    return {"status": "booking_declined", "message": "Acknowledge and continue with dental questions until the patient explicitly asks to book again."}
                session.consultation_declined = False
                session.consultation_agreed = True
        if not code and (args.get("ask_country") is True or session.voice_country_question_turn == turn):
            if args.get("ask_country") is True:
                session.consultation_agreed = True
                session.consultation_declined = False
            return self._ask_country()
        field = session.asking_for_field
        if session.pending_intl_city and not slots.get("city"):
            field = session.asking_for_field = "intl_city_confirm"
        if getattr(session, "_intl_last_turn", None) != turn and session.intl_location_handled_turn != turn:
            text = self._typed_turn_text()
            if not text:
                country = str(args.get("country") or "").strip()
                if not code or field == "country":
                    text = country
                elif country and args.get("country_correction") is True:
                    # Riya passes the bare country ("USA"). Short aliases (USA, US, UK, UAE) only count when said on
                    # their own, so "change country to USA" stayed India; the sentence uses the full name instead.
                    resolved = cu.resolve_country(country, fuzzy=True)
                    text = f"change country to {cu.country_name(resolved) if resolved else country}"
                elif field == "intl_city_confirm":
                    text = str(args.get("confirmation") or args.get("postal_code") or args.get("city") or "")
                elif field == "intl_city":
                    text = str(args.get("postal_code") or args.get("city") or "")
                    if not text and session.intl_city_options and args.get("confirmation") == "no":
                        text = "none of these"
                elif code != "IN" and (not slots.get("city") or cu.missing_brazil_cep(slots)):
                    text = str(args.get("postal_code") or "")
                    if not text:
                        text = cu.extract_postal(args.get("city"), code) or ""
                    if not text and args.get("postal_unavailable") is True:
                        text = "I don't know my postal code"
            if text:
                history = session.latest_client_history or session.get_history_turns()
                self.conversation_manager._update_country_and_international(text, history)
                session.intl_location_handled_turn = turn
            else:
                session.intl_reply_key = None

        code = slots.get("country_code")
        if code == "IN":
            return {"status": "india", "message": "The patient lives in India. Continue with Step 3: ask ONLY for their 6-digit area pincode, then call find_nearest_dentists as usual."}
        if not code:
            if any(args.get(k) for k in ("postal_code", "city")):
                # A postal code before the country was saved: the patient had usually named the country already
                # ("Spain") and Riya skipped the call, so asking "which country?" again annoyed the patient
                return {
                    "status": "country_needed",
                    "say_now": cu.intl_text("country_unclear", self._voice_lang()),
                    "message": "The country is not saved yet. If you already heard the patient name their country in "
                               "this call, call set_patient_location again NOW with that country AND this postal_code "
                               "(do not ask again). Only if they never named a country, speak 'say_now'.",
                }
            return {"status": "ask_again", "say_now": cu.intl_text("country_unclear", self._voice_lang())}

        key = session.intl_reply_key
        if not key or key == "review":
            key = self.international_location_prompt()
        status = {"ask_phone": "ok", "confirm_city": "confirm_city", "postal_not_found": "postal_not_found",
                  "postal_invalid": "ask_again"}.get(key, "need_location")
        message = "Speak only 'say_now' and wait."
        if key == "confirm_city":
            message += " " + LIVE_CITY_CONFIRMATION
        elif key == "ask_phone":
            message += " The city is saved. Call prepare_review_summary after the patient gives their mobile number in a new turn."
        elif key in ("postal_not_found", "choose_city"):
            message += " If the patient gives a corrected code, pass it as postal_code. If they name a city, pass it as city."
        else:
            message += " Pass the next location answer to set_patient_location."
        return {
            "status": status,
            "country": slots["country"],
            "city": slots.get("city") or "",
            "postal_code": slots.get("pincode") or "",
            "next_tool": "prepare_review_summary" if key == "ask_phone" else "set_patient_location",
            "say_now": cu.intl_text(key, self._voice_lang(), code,
                                     postal=slots.get("pincode") or session.intl_unmatched_postal,
                                     city=session.intl_city_label or slots.get("city") or ""),
            "message": message,
        }

    def international_location_prompt(self):
        session = self.session
        if cu.missing_brazil_cep(session.booking_slots):
            return "ask_postal"
        if session.booking_slots.get("city"):
            return "ask_phone"
        if session.pending_intl_city:
            return "confirm_city"
        if session.intl_city_options:
            return "choose_city"
        if session.asking_for_field == "intl_city" or not cu.has_postal_code(session.booking_slots.get("country_code")):
            return "ask_city"
        return "ask_postal"

    async def prepare_review_summary(self, args):
        """Server-checked review summary: Riya used to recite a summary with a number she never heard and only
        afterwards say the number was missing; and she sometimes cut the closing 'say submit or cancel' sentence."""
        from voice_agent.ai.conversation_manager import build_review_summary_text, get_missing_field_message
        from voice_agent.services.appointment_service import is_matched_doctor
        lang = self._voice_lang()[:2].lower()
        bs = self.session.booking_slots
        if self.session.consultation_declined and not bs.get("is_submitted"):
            return {"status": "booking_declined", "message": "Continue with dental questions until the patient explicitly asks to book again."}

        def ask(field, say_now=None):
            self.session.asking_for_field = field
            self.session.review_prepared_turn = None
            return {
                "status": "ask_again",
                "missing": field,
                "say_now": say_now or get_missing_field_message(lang, field),
                "message": "Do NOT speak any review summary. Say ONLY the 'say_now' text and wait for the patient.",
            }

        # Name and concern: what Riya understood (she hears the audio itself) wins over the backend's parse of the
        # speech transcript, which is random for Indian languages (the patient's "करू ने" = "yes, do it" was stored
        # as the concern and recited in the summary)
        def _arg(key):
            v = str(args.get(key) or "").strip()
            return "" if v.lower() in ("none", "null", "-", "--", "not provided", "unknown", "patient", "user") else v
        name_en = _arg("name_english")
        concern_en = _arg("concern_english")
        # In a voice call the session name / concern are no longer filled from captions, so Riya's English version
        # is the next best source before asking the patient again
        name = (_arg("name") or self.session.user_name or name_en or "").strip()
        concern = (_arg("concern") or self.session.user_concern or bs.get("message") or concern_en or "").strip()

        # Too early: the gatekeeper is only for the moment the patient has given their mobile number (the last
        # step). Called right after the concern it answered "pincode missing", so Riya skipped the consultation offer
        # and kept repeating "before submitting, tell me your pincode".
        intl_code = bs.get("country_code") if cu.is_international(bs) else None
        pin_now = "".join(filter(str.isdigit, str(bs.get("pincode") or "")))
        if not bs.get("country_code"):
            return ask("country", cu.intl_text("ask_country", lang))
        if intl_code:
            if cu.missing_brazil_cep(bs):
                return ask("intl_postal", cu.intl_text("ask_postal", lang, intl_code))
            if not bs.get("city"):
                message = "Call set_patient_location now with the last answer you heard to the location question. "
                missing = self.session.asking_for_field
                if self.session.pending_intl_city:
                    missing = "intl_city_confirm"
                    message += (
                        f"The server is waiting for confirmation of {self.session.pending_intl_city}. "
                        + LIVE_CITY_CONFIRMATION +
                        " If the patient already confirmed the city on an earlier audio turn, use that answer now."
                    )
                return {"status": "location_pending", "missing": missing,
                        "next_tool": "set_patient_location", "message": message}
            if self.session.intl_location_handled_turn == self.session.current_voice_turn_id:
                return ask("phone", cu.intl_text("ask_phone", lang, intl_code))
            typed = self._typed_turn_text()
            phone_input = _arg("phone")
            if typed:
                phone_input = typed if re.search(r"\d", typed) else ""
            national = cu.normalize_phone(phone_input, intl_code)
            if not phone_input and self.session.asking_for_field != "phone":
                national = cu.normalize_phone(bs.get("phone"), intl_code)
            if not national:
                bs["phone"] = ""
                self.session.last_review_summary_slots = {}
                self.session.last_review_summary_text = ""
                return ask("phone", cu.intl_text("phone_invalid", lang, intl_code))
        elif phone_from_user_turns(self._user_turn_texts(), pin_now)[0] == "none" and not normalize_mobile(bs.get("phone")):
            print("[REVIEW-SUMMARY] called before the patient gave a mobile number -> not_ready")
            return {
                "status": "not_ready",
                "message": "Ignore this call: the patient has not given their mobile number yet, so there is no summary. "
                           "Do NOT mention this check and do NOT recite any summary. Simply give the reply you would have given "
                           "to the patient's last message (if you were telling the nearest doctors, continue that). NEVER repeat "
                           "a question the patient has already answered (name, concern, consultation, pincode/area confirmation). "
                           "Call prepare_review_summary only after the patient says their mobile number.",
            }
        city = str(bs.get("city") or "").strip()
        pin = "".join(filter(str.isdigit, str(bs.get("pincode") or "")))
        # Exactly 10 digits only - never cut a longer number down to 10
        phone = normalize_mobile(args.get("phone")) or ""

        if not name:
            return ask("name")
        if not concern:
            return ask("concern")
        if intl_code:
            phone = cu.format_e164(national, intl_code)
            pin = bs.get("pincode") or "-"
        if not intl_code and len(pin) != 6:
            return ask("pincode")
        if not city:
            return ask("city")
        if not intl_code:
            # The patient's own transcript is the source of truth for the number (what the screen shows is what is
            # submitted). Riya used to invent numbers ('9193862652') or keep 10 digits of a 12-digit answer.
            said = self._user_turn_texts()
            status, said_phone = phone_from_user_turns(said, pin)
            if status == "wrong_length":
                print(f"[REVIEW-SUMMARY] patient said {said_phone} ({len(said_phone)} digits), not a 10-digit mobile -> asking again")
                bs["phone"] = ""
                return ask("phone", self.PHONE_NOT_10.get(lang))
            if status == "ok":
                if phone and phone != said_phone:
                    print(f"[REVIEW-SUMMARY] Gemini passed phone {phone}, transcript says {said_phone} -> using the transcript")
                phone = said_phone
            else:
                # Nothing usable in the transcript (spoken digits are often transcribed only partly): fall back to
                # Gemini's number, but only if 4+ of the patient's digits are inside it (or it is the stored number)
                if not phone and normalize_mobile(bs.get("phone")):
                    phone = normalize_mobile(bs.get("phone"))
                if not is_valid_indian_mobile(phone):
                    return ask("phone", self.PHONE_UNHEARD_11.get(lang))
                said_digits = [re.sub(r"\D", "", self._ascii_digits(t)) for t in said]
                heard = phone == normalize_mobile(bs.get("phone")) or \
                    any(phone in d or (len(d) >= 4 and d in phone) for d in said_digits)
                if not heard:
                    print(f"[REVIEW-SUMMARY] phone {phone} was never said by the patient -> asking again")
                    return ask("phone", self.PHONE_UNHEARD_11.get(lang))
            if not is_valid_indian_mobile(phone):
                return ask("phone", self.PHONE_NOT_10.get(lang))

        doctor = str(args.get("doctor_name") or bs.get("doctor_name") or "").strip()
        if doctor:
            doctor = await asyncio.to_thread(self._match_doctor, doctor, None) or ""
        is_update = bool(bs.get("is_submitted") or bs.get("submission_id"))
        text = build_review_summary_text(lang, name, phone, city, pin, concern, doctor, is_update=is_update,
                                         country=bs.get("country") if intl_code else None)
        if intl_code and bs.get("is_submitted") and phone != bs.get("phone"):
            bs["old_phone"] = bs.get("phone")
            bs["is_submitted"] = False
            self.session.slots_edited_after_submit = True

        # The CRM gets Riya's English version when she gives one (otherwise the service transliterates)
        crm_parts = (name_en or name).split()
        crm_message = concern_en or concern
        self.session.user_name = name
        self.session.user_concern = concern
        if crm_parts:
            bs["first_name"] = crm_parts[0]
            bs["last_name"] = " ".join(crm_parts[1:]) if len(crm_parts) > 1 else "-"
        bs["phone"] = phone
        bs["doctor_name"] = doctor
        bs["message"] = crm_message
        self.session.last_review_summary_slots = {
            "first_name": crm_parts[0], "last_name": " ".join(crm_parts[1:]) if len(crm_parts) > 1 else "-",
            "user_name": name_en or name,
            "phone": phone, "city": city, "pincode": pin, "message": crm_message, "user_concern": crm_message,
            "doctor_name": doctor,
        }
        # Spoken: only the opening and the closing 'submit / cancel' sentence. A ~25 s recital of every detail was
        # often cut off before the closing sentence (echo / noise barge-in stops the rest of the audio). The full
        # summary with every detail is shown on screen and saved in the transcript (see the turn-complete handler).
        spoken, _ = self._short_spoken_summary(text)
        self.session.last_review_summary_text = text
        self.session.review_prepared_turn = self.session.current_voice_turn_id
        self.session.asking_for_field = None
        print(f"[REVIEW-SUMMARY] ok: name={name!r} concern={concern!r} crm_message={crm_message!r} phone={phone}")
        # Show the full summary on screen right now. Gemini's own speech transcript lags behind the audio and was
        # sometimes cut to just "Sure!", so the patient never saw the details (and had to ask for them).
        self.session.pending_summary_card = text
        try:
            card_slots = self.session.get_frontend_slots()
            card_slots.update({
                "name": name,
                "user_name": name,
                "concern": concern,
                "message": crm_message,
                "city": city,
                "pincode": pin,
                "country": bs.get("country") or "",
                "country_code": bs.get("country_code") or "",
                "doctor_name": doctor,
                "phone": phone,
                "profession": getattr(self.session, "user_profession", "") or "",
            })
            await self.send_json({
                "type": "review_summary_card",
                "text": text,
                "turnId": self.session.current_voice_turn_id,
                "userName": name,
                "userConcern": concern,
                "userProfession": getattr(self.session, "user_profession", "") or "",
                "slots": card_slots,
            })
        except Exception as e:
            print(f"[WARN] Could not send review summary card: {e}")
        return {
            "status": "ok",
            "say_exactly": spoken,
            "instruction": "Speak 'say_exactly' word for word and COMPLETELY, to the very last word of the sentence asking "
                           "the patient to say 'submit' or 'cancel'. Do NOT read out the details (name, phone, city, pincode, "
                           "concern, doctor) - the full summary is shown to the patient on screen automatically. Do not add "
                           "anything else and do not ask another question.",
        }

    @staticmethod
    def _known_city(text):
        """The canonical USD city named in `text` ('Bharuch', 'ભરૂચ', 'भरूच', 'bharuch ma'), else ''."""
        from voice_agent.ai.conversation_manager import CITY_DOCTORS
        from voice_agent.services.appointment_service import transliterate_to_english
        from voice_agent.utils.helpers import MULTILINGUAL_CITY_MAP
        raw = str(text or "").strip()
        if not raw:
            return ""
        low = raw.lower()
        for alias, city in MULTILINGUAL_CITY_MAP.items():
            # Native-script names ('ભરૂચ' / 'भरूच') do not transliterate to the English spelling
            if city not in CITY_DOCTORS:
                continue
            a = alias.lower()
            hit = re.search(r"\b" + re.escape(a) + r"\b", low) if a.isascii() else (a in low)
            if hit:
                return city
        cands = [low]
        if any(ord(ch) > 127 for ch in raw):
            cands.append(transliterate_to_english(raw).lower())
        for cand in cands:
            cand = re.sub(r"[^a-z ]", " ", cand)
            for city in CITY_DOCTORS:
                if re.search(r"\b" + re.escape(city.lower()) + r"\b", cand):
                    return city
        return ""

    def find_dentists_in_city(self, args):
        """Doctors in another city the patient asked for (travel), nearest to their pincode / route first. The
        patient's residence city and pincode stay as they are. Chat mode already did this; voice only knew the
        nearest list of the patient's own pincode, so 'give me a Bharuch doctor' got Surat doctors again."""
        from voice_agent.ai.conversation_manager import CITY_DOCTORS
        from voice_agent.services.dentist_service import get_nearest_dentists_for_travel, get_doctor_city
        requested_city = str(args.get("city") or "").strip()
        if (not requested_city or requested_city.casefold() in {"nearest", "nearby", "closest"}
                or self.session.latest_typed_user_text.lstrip().startswith("SYSTEM INSTRUCTION")):
            return {"status": "no_destination", "message": "Continue the current booking step. A travel search needs a city the patient explicitly requests."}
        city = self._known_city(requested_city) or requested_city.title()
        bs = self.session.booking_slots
        dentists = []
        try:
            dentists = get_nearest_dentists_for_travel(bs.get("pincode") or "", bs.get("city") or "", city) or []
        except Exception as e:
            print(f"[WARN] find_dentists_in_city failed for {city}: {e}")
        if not dentists and city in CITY_DOCTORS:
            dentists = [{"name": n, "city": city} for n in CITY_DOCTORS[city]]
        entries = [{"name": d.get("name"), "clinic_city": get_doctor_city(d) or d.get("city") or ""} for d in dentists]
        in_city = [e for e in entries if e["clinic_city"].lower() == city.lower()]
        if not in_city:
            # No USD doctor in that city: the lookup returns the nearest ones elsewhere - never present them as "in" it
            nearest = entries[:3]
            if nearest:
                self._mark_dentists_recommended(dentists[:3], bs.get("pincode") or "", 0)
            return {
                "status": "none_in_city",
                "city": city,
                "nearest_elsewhere": nearest,
                "message": f"There is no USD Authorised Smile Designer in {city}. Say that in one short sentence"
                           + (", then name the nearest ones from 'nearest_elsewhere' WITH their clinic city" if nearest else "")
                           + ", and ask whether the patient would like one of them or a doctor near their own pincode. "
                             "Do NOT invent doctors and do NOT change the patient's own city or pincode.",
            }
        entries = in_city[:3]
        self._mark_dentists_recommended([d for d in dentists if d.get("name") in {e["name"] for e in entries}],
                                        bs.get("pincode") or "", 0)
        return {
            "status": "ok",
            "city": city,
            "dentists": entries,
            "message": f"Tell the patient the USD Authorised Smile Designer(s) in {city} (nearest to them first), each with "
                       "the clinic city, and ask whether they would like to consult one of them. Do NOT change or re-confirm "
                       "the patient's own city or pincode. One question only.",
        }

    def _match_doctor(self, name, city=None):
        """Doctor name as listed by the dentist API; the doctors Riya just named for this patient come first."""
        from voice_agent.services.appointment_service import is_matched_doctor
        return is_matched_doctor(name, city=city, preferred=getattr(self.session, "recommended_dentists", None) or [])

    def check_doctor(self, args):
        """Any USD Authorised doctor in any city. Gemini only knew the 3 nearest doctors of the pincode, so when the
        patient asked for Dr. Hafsha Saiyed (Bharuch) while living in Surat, Riya said she was not a USD designer."""
        from voice_agent.services.dentist_service import get_doctor_city, get_api_dentists, _doctor_key
        raw = str(args.get("doctor_name") or "").strip()
        # A city is not a doctor: 'Bharuch' was loosely matched to 'Dr. Bharat R. Patel'
        if self._known_city(raw) and not re.search(r"\bdr\b|doctor|ડૉ|ડો\.|डॉ", raw, re.IGNORECASE):
            return self.find_dentists_in_city({"city": raw})
        # Only the name Riya heard in the audio is checked. The speech-to-text caption is not used: its guess
        # ("Parikh" -> the static list's Dr. Kaveena Parikh) booked the wrong doctor.
        doc = self._match_doctor(raw, city=None) if raw else ""
        if not doc and raw:
            words = {w for w in _doctor_key(raw).split() if len(w) >= 3}
            same_name = [d for d in get_api_dentists() if words & set(_doctor_key(d.get("name")).split())]
            if 1 < len(same_name) <= 4:
                return {
                    "status": "ambiguous",
                    "options": [{"name": d.get("name"), "clinic_city": get_doctor_city(d)} for d in same_name],
                    "message": "More than one USD Authorised Smile Designer has that name. Ask the patient which one they "
                               "mean, naming each option with its clinic city. One question only.",
                }
        if not doc:
            return {
                "status": "not_found",
                "message": "No USD Authorised Smile Designer with that name was found - the name may have been misheard. "
                           "Politely ask the patient to say the doctor's name again (or the clinic city). Do NOT say the doctor "
                           "is not genuine, and do NOT repeat the earlier list unless the patient asks for it.",
            }
        clinic_city = get_doctor_city(doc) or ""
        bs = self.session.booking_slots
        if bs.get("doctor_name") != doc:
            bs["doctor_name"] = doc
            if bs.get("is_submitted") or bs.get("submission_id"):
                # A change after submission: the patient must re-confirm the updated summary
                bs["is_submitted"] = False
                self.session.slots_edited_after_submit = True
        return {
            "status": "authorised",
            "doctor_name": doc,
            "clinic_city": clinic_city,
            "message": f"YES - {doc} is a USD Authorised Smile Designer (clinic in {clinic_city}). Patients may choose any "
                       "authorised doctor, also in another city. Confirm the choice in one short sentence (say the clinic city), "
                       "then continue: if the review summary was already shown or the appointment was already submitted, call "
                       "prepare_review_summary for the updated summary; otherwise ask only the next missing detail.",
        }

    @staticmethod
    def _short_spoken_summary(text):
        """(spoken text, closing sentence): the summary's opening line + its closing 'submit / cancel' sentence."""
        lines = [l.strip() for l in str(text or "").splitlines() if l.strip()]
        if len(lines) < 3:
            return text, (lines[-1] if lines else "")
        opener = lines[0]
        if re.search(r"[:：]\s*$", opener):
            # "...અપડેટ કરી દીધી છે. તમારી અપડેટ કરેલી વિગતો:" -> drop the dangling "your details:" lead-in when a
            # full sentence (ending in . or ।) precedes it; otherwise end the line as a sentence
            m = re.match(r"^(.*[.।])\s+[^.।!?]+[:：]\s*$", opener)
            if m:
                opener = m.group(1)
            else:
                stop = "।" if re.search(r"[ऀ-ॿ]", opener) else "."
                opener = re.sub(r"\s*[:：]\s*$", stop, opener)
        return f"{opener} {lines[-1]}", lines[-1]

    def sync_pending_dentists_after_turn(self, bot_text):
        """After Gemini's turn: if it spoke the dentist list prepared during the city confirmation, the patient
        did not reject the area, so lock the city and record the dentists as recommended (as chat mode does)."""
        pending = getattr(self.session, "pending_dentists", None)
        if not pending or not bot_text:
            return
        low = bot_text.lower()
        # Gemini's speech transcript is often cut off ("તમારા પિનકોડ 394130 મુજબ, તમારા સૌથી નજીકના"), so the word
        # "nearest" is enough; the area question ("... વિસ્તારમાં રહો છો, બરાબર ને?") never contains it
        nearest_words = ("nearest", "નજીકના", "નજીકની", "नज़दीकी", "नजदीकी", "नजीकचे", "जवळचे", "ନିକଟତମ", "নিকটতম",
                         "அருகிலுள்ள", "సమీప", "ಹತ್ತಿರದ", "അടുത്തുള്ള", "ਨੇੜਲੇ")
        spoke_list = "smile designer" in low or any(w in low for w in nearest_words) or any(
            (d.get("name") or "").split()[-1].lower() in low for d in pending if (d.get("name") or "").split()
        )
        if not spoke_list:
            return
        pin_val = getattr(self.session, "pending_dentists_pincode", None) or self.session.booking_slots.get("pincode")
        # A rejected area clears pending_city, so a pending city for this same pincode means it was not rejected
        # (city_confirm_needed / asking_for_field are not reliable here: other slot parsing overwrites them)
        if getattr(self.session, "pending_city", None) and str(getattr(self.session, "pending_pincode", "") or "") == str(pin_val or ""):
            self._lock_pending_city(pin_val)
            print(f"[INFO] Voice city confirmed via dentist list: {pin_val} -> {self.session.booking_slots.get('city')}")
        self._mark_dentists_recommended(pending, pin_val, 0)
        print(f"[INFO] Voice dentists recommended for {pin_val}: {[d.get('name') for d in pending]}")

    def consume_review_summary(self):
        """A summary is good for exactly one submission. Afterwards neither a stray "yes" nor a later "book it" may
        re-submit it (or a pre-cancellation summary): the next submission needs a freshly recited summary."""
        txt = (getattr(self.session, "last_review_summary_text", "") or "").strip()
        if txt:
            self.session.consumed_summary_texts.add(txt)
        if self.session.last_review_summary_slots:
            # Kept so an explicit "re-submit my appointment" can reuse it
            self.session.last_consumed_summary_slots = dict(self.session.last_review_summary_slots)
        self.session.last_review_summary_slots = {}
        self.session.last_review_summary_text = ""

    async def request_spoken_correction(self, note):
        """Ask Gemini to speak a short correction as its next turn. At most one per patient turn: the reply to this
        note is flagged so it can never trigger another note."""
        ws = self.session.gemini_ws
        if not ws:
            return
        try:
            await ws.send(json.dumps({"realtimeInput": {"text": f"{note} Reply in the language of the patient's latest sentence (so far: {self._voice_lang()})."}}))
            self.session.awaiting_correction_reply = True
        except Exception as e:
            print(f"[WARN] Failed to send correction note to Gemini Live: {e}")

    def _booking_in_progress(self):
        return (self.session.consultation_agreed and not self.session.consultation_declined
                and not self.session.booking_slots.get("is_submitted"))

    async def _repair_booking_caption(self, audio, language, entry, index, caption_id):
        try:
            text = await asyncio.wait_for(transcribe_voice_data(audio, 24000, language_code=language), timeout=12)
            recovered = clean_assistant_text(text).strip()
            original = entry[1]
            history = self.session.transcript_history
            if (len(recovered) > len(original) and recovered.casefold().startswith(original.casefold().rstrip(".!?।…"))
                    and index < len(history) and history[index] is entry):
                history[index] = ("model", recovered)
                print(f"[VOICE CAPTION] RIYA: {recovered}")
                if self.session.is_client_connected:
                    await self.send_json({"type": "booking_caption", "captionId": caption_id, "text": recovered})
        except (TimeoutError, httpx.HTTPError, OSError):
            pass

    def _record_live_usage(self, usage):
        """Accumulates Gemini Live token usage per session (by modality) and logs USD/INR cost."""
        totals = getattr(self.session, "live_usage_totals", None)
        if totals is None:
            totals = self.session.live_usage_totals = {"turns": 0}
        totals["turns"] += 1
        for key in ("promptTokenCount", "responseTokenCount", "thoughtsTokenCount", "totalTokenCount"):
            totals[key] = totals.get(key, 0) + int(usage.get(key) or 0)
        for side, key, total_key in (("in", "promptTokensDetails", "promptTokenCount"),
                                     ("out", "responseTokensDetails", "responseTokenCount")):
            split = 0
            for d in usage.get(key) or []:
                name = f"{side}_{str(d.get('modality', 'UNKNOWN')).lower()}"
                totals[name] = totals.get(name, 0) + int(d.get("tokenCount") or 0)
                split += int(d.get("tokenCount") or 0)
            # Billed tokens that the modality breakdown leaves out (priced at the audio rate, see the cost function)
            unsplit = int(usage.get(total_key) or 0) - split
            if unsplit > 0:
                totals[f"{side}_unsplit"] = totals.get(f"{side}_unsplit", 0) + unsplit
        if usage.get("toolUsePromptTokenCount"):
            totals["toolUsePromptTokenCount"] = totals.get("toolUsePromptTokenCount", 0) + int(usage["toolUsePromptTokenCount"])
        # Any usage field the cost does not know about yet is printed once, so a new billing field is never missed
        known = {"promptTokenCount", "responseTokenCount", "thoughtsTokenCount", "totalTokenCount",
                 "promptTokensDetails", "responseTokensDetails", "toolUsePromptTokenCount"}
        new_fields = set(usage) - known - getattr(self.session, "live_usage_fields_seen", set())
        if new_fields:
            self.session.live_usage_fields_seen = getattr(self.session, "live_usage_fields_seen", set()) | new_fields
            print(f"[USAGE] new usage fields from Gemini (not priced): {json.dumps({k: usage[k] for k in new_fields})}")
        # A turn with a tool call runs the model twice (the call, then the reply after the tool response) and
        # usageMetadata sums both, so the real context size is the prompt count divided by the model calls.
        model_calls = 1 + getattr(self.session, "live_tool_rounds", 0)
        self.session.live_tool_rounds = 0
        context_tokens = int(usage.get("promptTokenCount") or 0) // model_calls
        print(f"[USAGE] turn prompt={usage.get('promptTokenCount', 0)} response={usage.get('responseTokenCount', 0)} "
              f"thoughts={usage.get('thoughtsTokenCount', 0)} model_calls={model_calls} context~{context_tokens} | session so far: {totals}")
        started = getattr(self.session, "live_usage_started_at", None)
        print(format_live_usage_cost(totals, minutes=(time.time() - started) / 60 if started else None))
        return context_tokens

    async def gemini_recv_loop(self, ws):
        city_caption = None
        booking_script = None
        muted_turn = None
        caption_audio_offset = 0
        if not hasattr(self.session, "cancelled_tool_call_ids") or self.session.cancelled_tool_call_ids is None:
            self.session.cancelled_tool_call_ids = set()
        try:
            async for raw_message in ws:
                if not self.session.is_client_connected:
                    break
                    
                response = json.loads(raw_message)

                if "toolCallCancellation" in response:
                    cancel_ids = (response.get("toolCallCancellation") or {}).get("ids") or []
                    if isinstance(cancel_ids, (list, tuple, set)):
                        self.session.cancelled_tool_call_ids.update(str(cid) for cid in cancel_ids if cid)
                    elif cancel_ids:
                        self.session.cancelled_tool_call_ids.add(str(cancel_ids))
                    self.session.live_tool_rounds = 0
                    print(f"[INFO] Gemini Live toolCallCancellation ids={cancel_ids}; reset live_tool_rounds=0")
                    if not any(k in response for k in ("usageMetadata", "toolCall", "serverContent", "sessionResumptionUpdate", "goAway", "setupComplete")):
                        continue

                if "usageMetadata" in response:
                    context_tokens = self._record_live_usage(response["usageMetadata"])
                    # Near the trim point the oldest turns (and the memory notes in them) are about to be dropped:
                    # re-send the memory note ONCE so name / concern / country / booking stay in the kept recent part.
                    # Re-armed only after the trim really shrank the context (every copy stays in the context).
                    last_context = getattr(self.session, "live_last_context_tokens", 0)
                    if context_tokens < last_context - 4000:
                        self.session.trim_note_resent = False
                    self.session.live_last_context_tokens = context_tokens
                    if context_tokens >= LIVE_CONTEXT_TRIGGER_TOKENS * 0.85 and not getattr(self.session, "trim_note_resent", False):
                        self.session.trim_note_resent = True
                        await self.sync_slots_to_gemini(force=True)

                # SESSION RESUMPTION UPDATES (Store fresh handle for zero-interruption reconnects)
                if "sessionResumptionUpdate" in response:
                    update = response["sessionResumptionUpdate"]
                    if update.get("resumable") and update.get("newHandle"):
                        # Updated many times per minute; not printed so the conversation log stays readable
                        self.session.gemini_resumption_handle = update["newHandle"]
                    continue

                # GOAWAY SIGNAL: Server signals upcoming connection closure. Cleanly close to trigger instant resumption
                if "goAway" in response:
                    go_away = response["goAway"]
                    time_left = go_away.get("timeLeft", "unknown")
                    print(f"[WARN] Gemini Live GoAway received (time left: {time_left}). Triggering clean session resumption...")
                    ios_debug_log(self.session, "srv_goaway", time_left=time_left)
                    await ws.close()
                    break

                if "setupComplete" in response:
                    print("[INFO] Gemini Live Setup Complete!")
                    ios_debug_log(self.session, "srv_setup_complete")
                    self.session.setup_complete_event.set()
                    if (self.session.user_name or self.session.user_concern
                            or getattr(self.session, "user_profession", "")
                            or self.session.booking_slots.get("country_code")):
                        await self.sync_slots_to_gemini(force=True)
                    continue

                # ⚡ TOOL CALL HANDLING (Direct Appointment Submission via Ultimate Smile Design API) ⚡
                if "toolCall" in response:
                    tool_call = response["toolCall"]
                    raw_function_calls = tool_call.get("functionCalls", [])
                    cancelled_ids = getattr(self.session, "cancelled_tool_call_ids", None) or set()
                    function_calls = []
                    for fc in raw_function_calls:
                        fc_id = fc.get("id")
                        if fc_id and str(fc_id) in cancelled_ids:
                            cancelled_ids.discard(str(fc_id))
                            print(f"[INFO] Skipping cancelled tool call id={fc_id} ({fc.get('name')})")
                            continue
                        function_calls.append(fc)
                    if not function_calls:
                        self.session.live_tool_rounds = 0
                        continue
                    self.session.live_tool_rounds = getattr(self.session, "live_tool_rounds", 0) + 1
                    self.session.note_turn_had_tool = True
                    ios_debug_log(self.session, "srv_tool_call", names=[fc.get("name") for fc in function_calls])
                    function_responses = []
                    # Booking scripts of this turn are written in the language the patient is speaking now
                    self._track_patient_language(getattr(self.session, "current_user_transcription", "") or "")
                    # Localized booking questions in the same batch use the newly requested language.
                    for fc in sorted(function_calls, key=lambda call: call.get("name") != "set_reply_language"):
                        func_name = fc.get("name")
                        func_id = fc.get("id")
                        args = fc.get("args", {})
                        print(f"[INFO] Gemini Live invoked Tool Call: {func_name} with args: {args}")
                        if func_name == "set_reply_language":
                            result = self.set_reply_language(args)
                            function_responses.append({"name": func_name, "id": func_id, "response": {"result": result}})
                            continue
                        if func_name == "lookup_knowledge":
                            function_responses.append({"name": func_name, "id": func_id,
                                                       "response": {"result": lookup_knowledge(args.get("topics"), args.get("intents"), args.get("question"))}})
                            continue
                        if (func_name == "submit_appointment_booking" and self.session.consultation_declined
                                and not self.session.booking_slots.get("is_submitted")):
                            function_responses.append({"name": func_name, "id": func_id, "response": {"result": {
                                "status": "booking_declined",
                                "message": "Continue with dental questions until the patient explicitly asks to book again.",
                            }}})
                            continue
                        # Show "Riya is submitting / cancelling / checking" so the pause during the lookup is explained
                        if func_name == "submit_appointment_booking":
                            await self.send_json({"type": "status_update", "status": "cancelling" if args.get("is_cancel") else "submitting"})
                        elif func_name in ("find_nearest_dentists", "prepare_review_summary", "check_doctor", "find_dentists_in_city"):
                            await self.send_json({"type": "status_update", "status": "checking"})
                        elif func_name == "set_patient_location":
                            code = self.session.booking_slots.get("country_code")
                            if cu.is_international(code) and cu.extract_postal(args.get("postal_code") or args.get("city"), code):
                                await self.send_json({"type": "status_update", "status": "checking"})
                        if func_name == "submit_appointment_booking":
                            # ⚡ The last VALID review summary the patient heard is the source of truth ⚡
                            # (last_review_summary_slots only ever holds summaries whose every field passed validation)
                            sum_slots = dict(getattr(self.session, "last_review_summary_slots", {}) or {})
                            if sum_slots:
                                for k, v in sum_slots.items():
                                    if v and str(v).lower() not in ["none", "null", "-", "--"]:
                                        self.session.booking_slots[k] = v
                                if sum_slots.get("user_name"):
                                    self.session.user_name = sum_slots["user_name"]
                                    u_p = sum_slots["user_name"].split()
                                    self.session.booking_slots["first_name"] = u_p[0]
                                    self.session.booking_slots["last_name"] = " ".join(u_p[1:]) if len(u_p) > 1 else "-"
                                if sum_slots.get("user_concern") or sum_slots.get("message"):
                                    self.session.user_concern = sum_slots.get("user_concern") or sum_slots.get("message")
                                    self.session.booking_slots["message"] = self.session.user_concern

                            # 1. Base slots from booking_slots & sum_slots
                            full_args = dict(self.session.booking_slots)
                            # Cancellation comes only from THIS turn (tool arg or the patient's words), never from an
                            # earlier cancel still stored in the slots (that turned a re-booking into another cancel)
                            full_args.pop('is_cancel', None)
                            if sum_slots:
                                for k, v in sum_slots.items():
                                    if v and str(v).lower() not in ['none', 'null', '-', '--']:
                                        if k not in full_args or not full_args[k]:
                                            full_args[k] = v
                            
                            # 2. Update with args from tool call
                            international = cu.is_international(self.session.booking_slots)
                            for k, v in args.items():
                                if international and k in ("country", "country_code", "pincode", "city", "phone", "doctor_name"):
                                    continue
                                if v and str(v).lower() not in ['none', 'null', '-', '--']:
                                    full_args[k] = v
                                    self.session.booking_slots[k] = v
                            
                            # 3. Check for explicitly updated slots in current user utterance
                            curr_u_text = str(getattr(self.session, 'current_user_transcription', '') or getattr(self.session, 'latest_typed_user_text', '') or '')
                            curr_u_lower = curr_u_text.lower().strip()
                            
                            if not international:
                                user_phone_match = re.search(r'\b[6-9]\d{9}\b', curr_u_text)
                                if user_phone_match:
                                    new_phone = user_phone_match.group(0)
                                    if self.session.booking_slots.get('phone') and self.session.booking_slots['phone'] != new_phone:
                                        self.session.booking_slots['old_phone'] = self.session.booking_slots['phone']
                                    full_args['phone'] = new_phone
                                    self.session.booking_slots['phone'] = new_phone
                                elif args.get('phone'):
                                    arg_phone = ''.join(filter(str.isdigit, str(args['phone'])))
                                    if len(arg_phone) == 10:
                                        if self.session.booking_slots.get('phone') and self.session.booking_slots['phone'] != arg_phone:
                                            self.session.booking_slots['old_phone'] = self.session.booking_slots['phone']
                                        full_args['phone'] = arg_phone
                                        self.session.booking_slots['phone'] = arg_phone

                                user_pin_match = re.search(r'\b[1-9]\d{5}\b', curr_u_text)
                                if user_pin_match:
                                    new_pin = user_pin_match.group(0)
                                    full_args['pincode'] = new_pin
                                    self.session.booking_slots['pincode'] = new_pin
                                elif args.get('pincode'):
                                    arg_pin = ''.join(filter(str.isdigit, str(args['pincode'])))
                                    if len(arg_pin) == 6:
                                        full_args['pincode'] = arg_pin
                                        self.session.booking_slots['pincode'] = arg_pin

                            if not full_args.get('message') and self.session.user_concern:
                                full_args['message'] = self.session.user_concern
                            # Ensure patient's confirmed residence city is NEVER overwritten by doctor's clinic city
                            if self.session.booking_slots.get('city') and getattr(self.session, 'city_manually_confirmed', False):
                                full_args['city'] = self.session.booking_slots['city']
                            if self.session.user_name:
                                u_p = self.session.user_name.split()
                                full_args['first_name'] = u_p[0]
                                full_args['last_name'] = ' '.join(u_p[1:]) if len(u_p) > 1 else '-'
                            # Guard against placeholder doctor phrases & canonicalize real doctor name
                            doc_val = str(full_args.get('doctor_name') or '').lower()
                            placeholder_words = ['हमारे डॉक्टर', 'અમારા ડૉક્ટર', 'our doctor', 'doctor in', 'ડોક્ટર છે', 'डॉक्टर हैं', 'ceramist', 'सिरामिस्ट', 'સેરેમિસ્ટ', 'haresh savani']
                            if any(pw in doc_val for pw in placeholder_words):
                                full_args['doctor_name'] = ''
                                self.session.booking_slots['doctor_name'] = ''
                            elif doc_val:
                                from voice_agent.services.appointment_service import is_matched_doctor
                                matched_d = self._match_doctor(full_args['doctor_name'], city=self.session.booking_slots.get('clinic_city') or full_args.get('clinic_city'))
                                if not matched_d:
                                    matched_d = self._match_doctor(full_args['doctor_name'], city=None)
                                if matched_d:
                                    full_args['doctor_name'] = matched_d
                                    self.session.booking_slots['doctor_name'] = matched_d
                            
                            sub_id = self.session.booking_slots.get('submission_id') or getattr(self.session, 'submitted_lead_id', None)
                            full_args['submission_id'] = sub_id
                            full_args['id'] = sub_id
                            if self.session.booking_slots.get('godaddy_id'):
                                full_args['godaddy_id'] = self.session.booking_slots.get('godaddy_id')
                            if self.session.booking_slots.get('api_id'):
                                full_args['api_id'] = self.session.booking_slots.get('api_id')
                            if self.session.booking_slots.get('old_phone'):
                                full_args['old_phone'] = self.session.booking_slots.get('old_phone')
                            if is_cancel_submit(curr_u_text):
                                full_args['is_cancel'] = True
                            full_args['is_update'] = bool(sub_id) or bool(self.session.booking_slots.get('is_submitted')) or bool(getattr(self.session, 'slots_edited_after_submit', False))
                            
                            # Guard: Check if user is actively requesting an edit/update without confirming submit
                            is_edit_request = any(ew in curr_u_lower for ew in [
                                'change', 'update', 'edit', 'instead', 'no my', 'no, my', 'spelling', 'mistake',
                                'wrong', 'incorrect', 'ખોટું', 'ખોટો', 'ખોટી', 'ખોટા', 'ખોટો છે', 'ખોટી છે', 'ખોટું છે',
                                'બદલ', 'બદલો', 'બદલવો', 'બદલવી', 'બદલવું', 'બદલવા', 'સુધાર', 'સુધારો', 'સુધારવો', 'સુધારવી', 'સુધારવું',
                                'ફેરફાર', 'ચેન્જ', 'ચેંજ', 'ચેંન્જ', 'અપડેટ', 'गलत', 'बदल', 'बदलो', 'बदलना', 'बदल दीजिए', 'बदल दो',
                                'सुधार', 'सुधारो', 'सुधारना', 'खो तो', 'खोटो', 'खोता', 'खोती', 'अपडेट', 'badlo', 'badlav', 'sudharo'
                            ])
                            is_explicit_sub = is_explicit_submit_command(curr_u_text)
                            is_user_affirmed = is_affirmative_submit(curr_u_text)
                            if any(w in curr_u_lower for w in ['sommeil', 'sommet', 'soit', 'somet', 'sammit', 'submarino']):
                                is_explicit_sub = True
                                is_user_affirmed = True
                            f_cancel = bool(full_args.get('is_cancel'))

                            # The summary the patient approved wins over tool args and transcript parsing
                            for k, v in sum_slots.items():
                                if v and str(v).lower() not in ['none', 'null', '-', '--']:
                                    full_args[k] = v
                            if sum_slots.get('user_concern'):
                                full_args['message'] = sum_slots['user_concern']

                            # Mandatory fields check before calling submit_consultation_appointment
                            f_fn = bool(full_args.get('first_name') and full_args['first_name'].lower() not in ['', 'none', 'null', 'patient', 'user'])
                            f_city = bool(full_args.get('city') and len(str(full_args['city']).strip()) >= 2 and str(full_args['city']).lower() not in ['none', 'null', 'india', ''])
                            f_pin = booking_pin_ok(full_args.get('pincode'), self.session.booking_slots)
                            f_msg = bool(full_args.get('message') and len(full_args['message'].strip()) >= 2 and full_args['message'].lower() not in ['none', 'null', 'dental consultation appointment request', ''])
                            f_phone = booking_phone_ok(full_args.get('phone'), self.session.booking_slots)

                            # Already submitted and unchanged (e.g. the patient only ASKED 'is my appointment submitted?'):
                            # the consumed summary used to make this answer 'NOT submitted' and re-recite the summary
                            submitted_unchanged = bool(self.session.booking_slots.get("is_submitted")) and not bool(self.session.booking_slots.get("is_cancel")) \
                                and not getattr(self.session, "slots_edited_after_submit", False)
                            if not f_cancel and submitted_unchanged:
                                print("[GUARD] submit_appointment_booking on an already submitted, unchanged appointment -> already_submitted")
                                result = {"status": "already_submitted", "message": "This appointment request is ALREADY successfully submitted and nothing has changed since. Do NOT submit again, do NOT say it is not submitted and do NOT recite the summary. Tell the patient in one short sentence that their appointment request is already submitted and our team will contact them soon."}
                            elif not f_cancel and not sum_slots:
                                print("[GUARD] Gemini Live attempted submit_appointment_booking without a valid review summary. Blocking.")
                                result = {
                                    "status": "waiting_confirmation",
                                    "message": "NOT submitted. There is no valid review summary yet. If the 10-digit mobile number (starting with 6-9) or any other detail is missing or invalid, ask for it first. If the city does not match the pincode, confirm the city from the pincode first. NEVER repeat the same summary you just recited: fix the wrong detail, then recite the corrected summary and ask the patient to say 'submit' or 'cancel'."
                                }
                            elif is_edit_request and not (is_explicit_sub or is_user_affirmed) and not f_cancel:
                                print(f"[GUARD] Gemini Live attempted submit_appointment_booking while user requested edit without submitting ('{curr_u_text}'). Blocking submission.")
                                self.session.booking_slots["is_submitted"] = False
                                self.session.slots_edited_after_submit = True
                                result = {
                                    "status": "edit_in_progress",
                                    "message": "User is updating/changing details. DO NOT submit yet! Ask for the updated detail, update summary, and wait for confirmation."
                                }
                            elif not f_cancel and not (is_explicit_sub or is_user_affirmed):
                                print(f"[GUARD] Gemini Live attempted premature submit_appointment_booking without user confirmation ('{curr_u_text}'). Blocking.")
                                result = {
                                    "status": "waiting_confirmation",
                                    "message": "Appointment summary is prepared. Do NOT submit yet! Recite the full summary and ask patient to say 'submit' to confirm or 'cancel' to cancel."
                                }
                            elif not f_cancel and not (f_fn and f_city and f_pin and f_msg and f_phone):
                                missing_name = "phone"
                                if not f_fn: missing_name = "patient name"
                                elif not f_msg: missing_name = "dental concern"
                                elif not f_city: missing_name = "city"
                                elif not f_pin: missing_name = "6-digit area pincode"
                                result = {
                                    "status": "error",
                                    "missing_field": missing_name,
                                    "message": f"Cannot submit appointment! The required field '{missing_name}' has not been provided yet. Ask patient to provide their {missing_name} first."
                                }
                            else:
                                result = await submit_consultation_appointment(full_args)
                            if result.get("status") == "success" and not getattr(self.session, "profession_done", False) and not getattr(self.session, "user_profession", ""):
                                from voice_agent.ai.conversation_manager import profession_question_text
                                result = dict(result)
                                result["next_step"] = (
                                    "Tell the patient the result in one short sentence, then end your reply with ONLY this "
                                    f"question, in the patient's language: '{profession_question_text(self._voice_lang())}'"
                                )
                            elif result.get("status") == "success":
                                result = dict(result)
                                result["next_step"] = ("Tell the patient the result in one short sentence. Do NOT ask about their "
                                                       "profession - it was already asked earlier in this conversation.")
                            if result.get("status") == "success":
                                self.session.booking_slots["is_submitted"] = True
                                self.session.slots_edited_after_submit = False
                                self.session.last_submit_turn_id = self.session.current_voice_turn_id
                                self.consume_review_summary()
                                if full_args.get("is_cancel"):
                                    self.session.booking_slots["is_cancel"] = True
                                    self.session.pending_cancellation = False
                                else:
                                    self.session.booking_slots["is_cancel"] = False
                                if isinstance(result.get("details"), dict):
                                    ret_id = result["details"].get("id") or result["details"].get("submission_id")
                                    if ret_id:
                                        self.session.booking_slots["submission_id"] = ret_id
                                        self.session.submitted_lead_id = ret_id
                                    if result["details"].get("godaddy_id"):
                                        self.session.booking_slots["godaddy_id"] = result["details"]["godaddy_id"]
                                    if result["details"].get("api_id"):
                                        self.session.booking_slots["api_id"] = result["details"]["api_id"]
                                for k, v in full_args.items():
                                    if v is not None:
                                        if k in ('is_submitted', 'is_cancel', 'is_update'):
                                            pass  # set from the backend result above; this pre-submit copy (is_submitted=False) must not undo it
                                        elif isinstance(v, bool):
                                            self.session.booking_slots[k] = v
                                        else:
                                            self.session.booking_slots[k] = str(v)
                                await self.send_json({
                                    "type": "sync_slots",
                                    "slots": self.session.get_frontend_slots(),
                                    "userProfession": getattr(self.session, "user_profession", "") or "",
                                })
                            function_responses.append({
                                "name": func_name,
                                "id": func_id,
                                "response": {"result": result}
                            })
                        elif func_name == "find_nearest_dentists" and cu.is_international(
                                self.session.booking_slots.get("country_code") or self.session.remembered_country_code):
                            function_responses.append({"name": func_name, "id": func_id, "response": {"result": {
                                "status": "not_applicable",
                                "message": self._remembered_country_rule() + " Do NOT name any doctor now. If the patient "
                                           "gave a postal code or city, call set_patient_location with it; otherwise continue "
                                           "the current step.",
                            }}})
                            continue
                        elif func_name == "find_nearest_dentists" and self.session.consultation_declined:
                            raw_decl_pin = re.sub(r"\D", "", self._ascii_digits(str(args.get("pincode") or "")))
                            if (self.session.booking_slots.get("country_code") == "IN"
                                    and len(raw_decl_pin) == 6
                                    and (getattr(self.session, "pincode_asked_by_bot", False) or self._user_said_pincode(raw_decl_pin))):
                                self.session.consultation_declined = False
                                self.session.consultation_agreed = True
                            else:
                                function_responses.append({"name": func_name, "id": func_id, "response": {"result": {
                                    "status": "booking_declined",
                                    "message": "The patient previously declined booking. Do NOT say their pincode is invalid; politely ask if they want to book an appointment again, and if they confirm call set_patient_location with ask_country=true and reopen_requested=true.",
                                }}})
                                continue
                        if func_name == "find_nearest_dentists" and not self.session.booking_slots.get("country_code"):
                            function_responses.append({"name": func_name, "id": func_id,
                                                       "response": {"result": self._ask_country()}})
                        elif func_name == "find_nearest_dentists" and cu.is_international(self.session.booking_slots):
                            function_responses.append({"name": func_name, "id": func_id, "response": {"result": {
                                "status": "not_applicable",
                                "message": "Continue the international booking at its current step. Use set_patient_location for the postal code or city, and prepare_review_summary after the patient gives their mobile number.",
                            }}})
                        elif func_name == "find_nearest_dentists":
                            pin_val = str(args.get("pincode") or "").strip()
                            if not pin_val and self.session.booking_slots.get("pincode"):
                                pin_val = self.session.booking_slots.get("pincode")
                            try:
                                offset_val = int(args.get("offset") or 0)
                            except (TypeError, ValueError):
                                offset_val = 0

                            actual_pincode = self.session.booking_slots.get("pincode", "")
                            curr_u_text = str(getattr(self.session, "current_user_transcription", "") or "")
                            latest_typed = str(getattr(self.session, "latest_typed_user_text", "") or "")
                            # Gemini passes the pincode the way the patient said it ("39 41 30", "394-130"): digits only.
                            # With the spaces it looked like a NEW pincode and the area question was asked again and again.
                            pin_val = re.sub(r"\D", "", self._ascii_digits(pin_val))
                            said_pin = bool(pin_val) and self._user_said_pincode(pin_val)
                            user_spoke_pin = bool(pin_val and len(pin_val) == 6 and pin_val.isdigit() and said_pin)

                            # Gemini invented pincodes (380001 / 390001) right after the concern and started the
                            # booking. Accept a pincode only if the patient said it, Riya asked for it (the transcript
                            # can garble the digits), or it is the booking's / pending pincode already.
                            known_pins = {str(actual_pincode or ""), str(getattr(self.session, "pending_pincode", "") or "")}
                            if pin_val and pin_val not in known_pins and not said_pin and not getattr(self.session, "pincode_asked_by_bot", False):
                                print(f"[GUARD] Gemini Live invented pincode '{pin_val}' (patient never said it, Riya never asked). Rejected.")
                                function_responses.append({
                                    "name": func_name,
                                    "id": func_id,
                                    "response": {"result": {
                                        "status": "pincode_not_given",
                                        "message": (
                                            f"REJECTED: the patient has NOT told you any pincode - '{pin_val}' was invented. Do NOT use it and do "
                                            "NOT name any city, area or doctor. Continue the normal flow from where it is: acknowledge the "
                                            "patient's dental concern if you have not yet, then ask whether they would like to book a "
                                            "consultation; only after they agree, ask ONLY for their 6-digit area pincode. Ask one question only."
                                        )
                                    }}
                                })
                                continue

                            from voice_agent.services.dentist_service import validate_pincode_online, get_pincode_city_info, get_nearest_dentists, format_city_confirm_speech
                            is_valid_pin, detected_pin_city, pin_err = await asyncio.to_thread(validate_pincode_online, pin_val)
                            city_info = (await asyncio.to_thread(get_pincode_city_info, pin_val)) if is_valid_pin else {}
                            canonical_city = city_info.get("canonical_city") or detected_pin_city or ""
                            display_city = city_info.get("display_city") or detected_pin_city or ""
                            sub_area = city_info.get("area") or ""

                            needs_city_confirmation = False
                            area_just_confirmed = False
                            # The area question for THIS pincode is already pending: a call in a LATER turn is the
                            # second call, made after the patient answered it -> lock the area and list the doctors.
                            # It must never ask the area question again (that was the "Sayan vistaar" loop; the
                            # residence-change check below re-asked it on every call while the old pincode was booked).
                            pending_same_pin = bool(getattr(self.session, "pending_city", None)) and \
                                str(getattr(self.session, "pending_pincode", "") or "") == pin_val
                            asked_turn = getattr(self.session, "city_confirm_turn_id", None)
                            waiting_for_answer = False
                            if not is_valid_pin:
                                print(f"[WARN] Gemini Live attempted find_nearest_dentists with invalid/unregistered pincode '{pin_val}': {pin_err}")
                                result = {
                                    "status": "error",
                                    "message": f"Pincode '{pin_val}' is invalid or not found in India Post records! You MUST NOT accept it and you MUST NOT name any doctor. Tell the patient that pincode {pin_val} was not found in postal records, and ask for their correct 6-digit area pincode."
                                }
                            elif pending_same_pin and asked_turn is not None and asked_turn == self.session.current_voice_turn_id:
                                # Called again in the same reply, before the patient could answer
                                print(f"[INFO] find_nearest_dentists called again before the patient answered the area question ({pin_val})")
                                waiting_for_answer = True
                                result = {
                                    "status": "wait_for_patient",
                                    "message": "The patient has NOT answered the area question yet. Do not call this tool again now and do "
                                               "not name any doctor. If you have not asked it yet, ask ONLY the area question, then wait.",
                                }
                            elif pending_same_pin and asked_turn is not None:
                                is_change = bool(actual_pincode and actual_pincode != pin_val)
                                self._lock_pending_city(pin_val)
                                if is_change:
                                    self.session.recommended_dentists = []
                                    if self.session.booking_slots.get("submission_id") or getattr(self.session, "submitted_lead_id", None):
                                        self.session.slots_edited_after_submit = True
                                        self.session.booking_slots["is_submitted"] = False
                                area_just_confirmed = True
                                print(f"[INFO] Gemini Live find_nearest_dentists area confirmed by patient: {pin_val} -> {self.session.booking_slots.get('city')}")
                            elif self.begin_residence_change(pin_val, canonical_city, display_city, sub_area):
                                needs_city_confirmation = True
                            elif not getattr(self.session, "city_pincode_locked", False) and not self.session.booking_slots.get("city"):
                                if getattr(self.session, "pending_city", None) and (not user_spoke_pin or getattr(self.session, "pending_pincode", "") == pin_val):
                                    # Second call after the patient confirmed the area
                                    self._lock_pending_city(pin_val)
                                    area_just_confirmed = True
                                    print(f"[INFO] Gemini Live find_nearest_dentists city confirmed: {pin_val} -> {self.session.booking_slots['city']}")
                                else:
                                    self.session.pending_pincode = pin_val
                                    self.session.pending_city = canonical_city
                                    self.session.pending_display_city = display_city
                                    self.session.pending_area = sub_area
                                    self.session.city_confirm_needed = True
                                    self.session.asking_for_field = "city_confirmation"
                                    needs_city_confirmation = True
                            elif user_spoke_pin and not actual_pincode:
                                self.session.booking_slots["pincode"] = pin_val

                            if not is_valid_pin or waiting_for_answer:
                                pass
                            elif needs_city_confirmation:
                                # Two separate calls: this one returns ONLY the area question. Giving Gemini the area
                                # question and the doctor list in one result made it speak the area question again
                                # after the patient's "yes" (over and over). The doctor list comes from the second call.
                                self.session.city_confirm_turn_id = self.session.current_voice_turn_id
                                self.session.pending_dentists = None
                                confirm_text = format_city_confirm_speech(pin_val, display_city, self._voice_lang())
                                city_caption = (self.session.current_voice_turn_id, confirm_text)
                                print(f"[INFO] Gemini Live find_nearest_dentists paused for city confirmation: {pin_val} -> {display_city} (canonical: {canonical_city})")
                                result = {
                                    "status": "need_city_confirmation",
                                    "pincode": pin_val,
                                    "detected_city": display_city,
                                    "say_now": confirm_text,
                                    "message": (
                                        "Say ONLY the 'say_now' text (the area question) and stop. Do NOT name any doctor and do NOT ask anything else. "
                                        "This area question is asked ONLY ONCE. When the patient answers yes / haan / ha / barabar / right / correct "
                                        f"(or anything that does not say the area is wrong), call find_nearest_dentists again with pincode {pin_val} "
                                        "BEFORE you reply, and speak the doctor list it returns - NEVER ask the area question again. "
                                        "Only if the patient says the area is wrong, ask for their correct 6-digit pincode."
                                    ),
                                }
                            else:
                                dentists_slice, total_count, next_offset = await asyncio.to_thread(get_nearest_dentists, pin_val, offset_val, 3)
                                self._mark_dentists_recommended(dentists_slice, pin_val, offset_val)
                                speech = self._dentist_speech(dentists_slice, pin_val, offset_val, after_city_confirm=area_just_confirmed)
                                print(f"[INFO] Gemini Live find_nearest_dentists for {pin_val} (offset {offset_val}): {[d.get('name') for d in dentists_slice]}")
                                result = self._dentist_success_result(dentists_slice, total_count, next_offset, pin_val, offset_val, speech)
                            function_responses.append({
                                "name": func_name,
                                "id": func_id,
                                "response": {"result": result}
                            })
                        elif func_name == "prepare_review_summary":
                            result = await self.prepare_review_summary(args)
                            print(f"[INFO] prepare_review_summary -> {result.get('status')} {result.get('missing') or ''}")
                            function_responses.append({"name": func_name, "id": func_id, "response": {"result": result}})
                        elif func_name == "set_patient_location":
                            result = await asyncio.to_thread(self.set_patient_location, args)
                            if result["status"] == "confirm_city":
                                city_caption = (self.session.current_voice_turn_id, result["say_now"])
                            print(f"[INFO] set_patient_location {args} -> {result.get('status')}")
                            function_responses.append({"name": func_name, "id": func_id, "response": {"result": result}})
                            if result["status"] == "ok":
                                await self.send_json({
                                    "type": "sync_slots",
                                    "slots": self.session.get_frontend_slots(),
                                    "userProfession": getattr(self.session, "user_profession", "") or "",
                                })
                        elif func_name == "find_dentists_in_city":
                            result = await asyncio.to_thread(self.find_dentists_in_city, args)
                            print(f"[INFO] find_dentists_in_city {args.get('city')!r} -> {result.get('status')} {[d.get('name') for d in result.get('dentists', [])]}")
                            function_responses.append({"name": func_name, "id": func_id, "response": {"result": result}})
                        elif func_name == "check_doctor":
                            result = await asyncio.to_thread(self.check_doctor, args)
                            print(f"[INFO] check_doctor {args.get('doctor_name')!r} -> {result.get('status')} {result.get('doctor_name') or ''}")
                            function_responses.append({"name": func_name, "id": func_id, "response": {"result": result}})
                        else:
                            function_responses.append({
                                "name": func_name,
                                "id": func_id,
                                "response": {"result": {"status": "error", "message": f"Unknown tool: {func_name}"}}
                            })
                    
                    for reply in function_responses:
                        result = reply.get("response", {}).get("result")
                        if isinstance(result, dict):
                            script = result.get("say_now") or result.get("say_exactly")
                            if isinstance(script, str) and script.strip():
                                booking_script = (self.session.current_voice_turn_id, script.strip())
                    tool_response_message = {
                        "toolResponse": {
                            "functionResponses": function_responses
                        }
                    }
                    tool_payload = json.dumps(tool_response_message)
                    await ws.send(tool_payload)
                    print(f"[USAGE] tool response {[r.get('name') for r in function_responses]}: {len(tool_payload)} chars")
                    continue
                    
                server_content = response.get("serverContent", {})
                if not server_content:
                    continue
                    
                # OFFICIAL GEMINI VAD BARGE-IN / INTERRUPTION HANDLING
                if server_content.get("interrupted"):
                    self._track_consultation_offer(self.session.full_bot_reply)
                    city_caption = None
                    booking_script = None
                    muted_turn = None
                    caption_audio_offset = 0
                    print("[INFO] Gemini Official VAD Interruption / Barge-in Detected!")
                    ios_debug_log(self.session, "srv_interrupted")
                    self.session.is_interrupted = True
                    self.session.display_str = ""
                    self.session.full_bot_reply = ""
                    self.session.assistant_audio_buffer = bytearray()
                    self.session.live_pcm_buffer = bytearray()
                    
                    # Cut off assistant playback in frontend immediately
                    await self.send_json({
                        "type": "interrupted",
                        "turnId": self.session.current_voice_turn_id
                    })
                        
                    await asyncio.sleep(0.05)
                    if self.session.is_client_connected:
                        self.session.is_interrupted = False
                    else:
                        return
                
                if self.session.is_interrupted:
                    if server_content.get("turnComplete") or server_content.get("generationComplete") or "outputTranscription" in server_content or "modelTurn" in server_content:
                        self.session.is_interrupted = False
                    else:
                        return
                
                # NATIVE GEMINI LIVE REAL-TIME TRANSCRIPTIONS (REAL-TIME STREAMING SUBTITLES)
                if "outputTranscription" in server_content:
                    self._track_live_decline(allow_short=True)
                    raw_chunk = server_content["outputTranscription"].get("text", "")
                    ios_debug_log(self.session, "srv_said", text=raw_chunk)
                    bot_chunk = re.sub(r"\d{1,2}:\d{2}(:\d{2})?(\.\d+)?\s*-->\s*\d{1,2}:\d{2}(:\d{2})?(\.\d+)?", "", raw_chunk)
                    bot_chunk = re.sub(r"^\s*\d{1,2}:\d{2}(:\d{2})?\s*$", "", bot_chunk)
                    if bot_chunk:
                        if self._booking_in_progress():
                            full = self.session.full_bot_reply + bot_chunk
                            loop = re.search(r"(?:[0૦०][\s,.-]*){16,}|(?:\b(?:zero|શૂન્ય|જીરો|शून्य|जीरो|ज़ीरो)[\s,.-]+){16}", full, re.I)
                            if loop:
                                self.session.full_bot_reply = full[:loop.start()].rstrip()
                                self.session.display_str = self.session.full_bot_reply
                                bot_chunk = ""
                                if muted_turn != self.session.current_voice_turn_id:
                                    muted_turn = self.session.current_voice_turn_id
                                    self.session.live_pcm_buffer.clear()
                                    await self.send_json({"type": "stop_booking_audio", "text": self.session.display_str})
                            elif muted_turn == self.session.current_voice_turn_id:
                                bot_chunk = ""
                            elif bot_chunk.strip():
                                caption_audio_offset = len(self.session.assistant_audio_buffer)
                        self.session.full_bot_reply += bot_chunk
                        self.session.display_str += bot_chunk
                        # The summary card is already on screen; Riya's spoken short version of it is not shown again
                        if getattr(self.session, "pending_summary_card", ""):
                            bot_chunk = ""
                        
                        if bot_chunk and not self._hold_audio_until_country_check():
                            best_tag = detect_best_tag(self.session.latest_typed_user_text, self.session.display_str)
                            await self.send_json({
                                "type": "bot_text_chunk",
                                "text": bot_chunk,
                                "tag": best_tag,
                                "turnId": self.session.current_voice_turn_id
                            })

                if "inputTranscription" in server_content:
                    raw_user_chunk = server_content["inputTranscription"].get("text", "")
                    ios_debug_log(self.session, "srv_heard", text=raw_user_chunk)
                    user_chunk = clean_hallucinations(raw_user_chunk)
                    if user_chunk:
                        self.session.current_user_transcription += user_chunk
                        self._track_live_decline()
                        self.session.has_user_spoken = True
                        await self.send_json({
                            "type": "user_text_chunk",
                            "text": user_chunk,
                            "turnId": self.session.current_voice_turn_id,
                            "slots": self.session.get_frontend_slots(),
                            "userName": self.session.user_name,
                            "userConcern": self.session.user_concern,
                            "userProfession": getattr(self.session, "user_profession", "") or "",
                            "userCity": self.session.booking_slots.get("city"),
                            "userCountry": self.session.booking_slots.get("country"),
                            "userCountryCode": self.session.booking_slots.get("country_code"),
                            "userPincode": self.session.booking_slots.get("pincode"),
                            "userDoctor": self.session.booking_slots.get("doctor_name"),
                            "userPhone": self.session.booking_slots.get("phone")
                        })

                if "modelTurn" in server_content:
                    parts = server_content["modelTurn"].get("parts", [])
                    for part in parts:
                        if "functionCall" in part:
                            fc = part["functionCall"]
                            func_name = fc.get("name")
                            args = fc.get("args", {})
                            if (func_name == "submit_appointment_booking" and self.session.consultation_declined
                                    and not self.session.booking_slots.get("is_submitted")):
                                continue
                            if func_name == "submit_appointment_booking":
                                # ⚡ The last VALID review summary the patient heard is the source of truth ⚡
                                sum_slots = dict(getattr(self.session, "last_review_summary_slots", {}) or {})
                                if sum_slots:
                                    for k, v in sum_slots.items():
                                        if v and str(v).lower() not in ["none", "null", "-", "--"]:
                                            self.session.booking_slots[k] = v
                                    if sum_slots.get("user_name"):
                                        self.session.user_name = sum_slots["user_name"]
                                        u_p = sum_slots["user_name"].split()
                                        self.session.booking_slots["first_name"] = u_p[0]
                                        self.session.booking_slots["last_name"] = " ".join(u_p[1:]) if len(u_p) > 1 else "-"
                                    if sum_slots.get("user_concern") or sum_slots.get("message"):
                                        self.session.user_concern = sum_slots.get("user_concern") or sum_slots.get("message")
                                        self.session.booking_slots["message"] = self.session.user_concern
                                if not self.session.booking_slots.get("message") and self.session.user_concern:
                                    self.session.booking_slots["message"] = self.session.user_concern

                                # 1. Base slots from booking_slots & sum_slots
                                full_args = dict(self.session.booking_slots)
                                full_args.pop('is_cancel', None)  # cancellation only from this turn, see the toolCall path
                                if sum_slots:
                                    for k, v in sum_slots.items():
                                        if v and str(v).lower() not in ['none', 'null', '-', '--']:
                                            if k not in full_args or not full_args[k]:
                                                full_args[k] = v
                                
                                # 2. Update with args from tool call
                                international = cu.is_international(self.session.booking_slots)
                                for k, v in args.items():
                                    if international and k in ("country", "country_code", "pincode", "city", "phone", "doctor_name"):
                                        continue
                                    if v and str(v).lower() not in ['none', 'null', '-', '--']:
                                        full_args[k] = v
                                        self.session.booking_slots[k] = v
                                
                                # 3. Check for explicitly updated slots in current user utterance
                                curr_u_text = str(getattr(self.session, 'current_user_transcription', '') or getattr(self.session, 'latest_typed_user_text', '') or '')
                                curr_u_lower = curr_u_text.lower().strip()
                                
                                if not international:
                                    user_phone_match = re.search(r'\b[6-9]\d{9}\b', curr_u_text)
                                    if user_phone_match:
                                        new_phone = user_phone_match.group(0)
                                        if self.session.booking_slots.get('phone') and self.session.booking_slots['phone'] != new_phone:
                                            self.session.booking_slots['old_phone'] = self.session.booking_slots['phone']
                                        full_args['phone'] = new_phone
                                        self.session.booking_slots['phone'] = new_phone
                                    elif args.get('phone'):
                                        arg_phone = ''.join(filter(str.isdigit, str(args['phone'])))
                                        if len(arg_phone) == 10:
                                            if self.session.booking_slots.get('phone') and self.session.booking_slots['phone'] != arg_phone:
                                                self.session.booking_slots['old_phone'] = self.session.booking_slots['phone']
                                            full_args['phone'] = arg_phone
                                            self.session.booking_slots['phone'] = arg_phone

                                    user_pin_match = re.search(r'\b[1-9]\d{5}\b', curr_u_text)
                                    if user_pin_match:
                                        new_pin = user_pin_match.group(0)
                                        full_args['pincode'] = new_pin
                                        self.session.booking_slots['pincode'] = new_pin
                                    elif args.get('pincode'):
                                        arg_pin = ''.join(filter(str.isdigit, str(args['pincode'])))
                                        if len(arg_pin) == 6:
                                            full_args['pincode'] = arg_pin
                                            self.session.booking_slots['pincode'] = arg_pin

                                    if not full_args.get('message') and self.session.user_concern:
                                        full_args['message'] = self.session.user_concern
                                # Ensure patient's confirmed residence city is NEVER overwritten by doctor's clinic city
                                if self.session.booking_slots.get('city') and getattr(self.session, 'city_manually_confirmed', False):
                                    full_args['city'] = self.session.booking_slots['city']
                                if self.session.user_name:
                                    u_p = self.session.user_name.split()
                                    full_args['first_name'] = u_p[0]
                                    full_args['last_name'] = ' '.join(u_p[1:]) if len(u_p) > 1 else '-'
                                # Guard against placeholder doctor phrases & canonicalize real doctor name
                                doc_val = str(full_args.get('doctor_name') or '').lower()
                                placeholder_words = ['हमारे डॉक्टर', 'અમારા ડૉક્ટર', 'our doctor', 'doctor in', 'ડોક્ટર છે', 'डॉक्टर हैं', 'ceramist', 'सिरामिस्ट', 'સેરેમિસ્ટ', 'haresh savani']
                                if any(pw in doc_val for pw in placeholder_words):
                                    full_args['doctor_name'] = ''
                                    self.session.booking_slots['doctor_name'] = ''
                                elif doc_val:
                                    from voice_agent.services.appointment_service import is_matched_doctor
                                    matched_d = self._match_doctor(full_args['doctor_name'], city=self.session.booking_slots.get('clinic_city') or full_args.get('clinic_city'))
                                    if not matched_d:
                                        matched_d = self._match_doctor(full_args['doctor_name'], city=None)
                                    if matched_d:
                                        full_args['doctor_name'] = matched_d
                                        self.session.booking_slots['doctor_name'] = matched_d
                                
                                sub_id = self.session.booking_slots.get('submission_id') or getattr(self.session, 'submitted_lead_id', None)
                                full_args['submission_id'] = sub_id
                                full_args['id'] = sub_id
                                if self.session.booking_slots.get('godaddy_id'):
                                    full_args['godaddy_id'] = self.session.booking_slots.get('godaddy_id')
                                if self.session.booking_slots.get('api_id'):
                                    full_args['api_id'] = self.session.booking_slots.get('api_id')
                                if self.session.booking_slots.get('old_phone'):
                                    full_args['old_phone'] = self.session.booking_slots.get('old_phone')
                                if is_cancel_submit(curr_u_text):
                                    full_args['is_cancel'] = True
                                full_args['is_update'] = bool(sub_id) or bool(self.session.booking_slots.get('is_submitted')) or bool(getattr(self.session, 'slots_edited_after_submit', False))
                                
                                # Guard: Check if user is actively requesting an edit/update without confirming submit
                                is_edit_request = any(ew in curr_u_lower for ew in [
                                    'change', 'update', 'edit', 'instead', 'no my', 'no, my', 'spelling', 'mistake',
                                    'wrong', 'incorrect', 'ખોટું', 'ખોટો', 'ખોટી', 'ખોટા', 'ખોટો છે', 'ખોટી છે', 'ખોટું છે',
                                    'બદલ', 'બદલો', 'બદલવો', 'બદલવી', 'બદલવું', 'બદલવા', 'સુધાર', 'સુધારો', 'સુધારવો', 'સુધારવી', 'સુધારવું',
                                    'ફેરફાર', 'ચેન્જ', 'ચેંજ', 'ચેંન્જ', 'અપડેટ', 'गलत', 'बदल', 'बदलो', 'बदलना', 'बदल दीजिए', 'बदल दो',
                                    'सुधार', 'सुधारो', 'सुधारना', 'खो तो', 'खोटो', 'खोता', 'खोती', 'अपडेट', 'badlo', 'badlav', 'sudharo'
                                ])
                                is_explicit_sub = is_explicit_submit_command(curr_u_text)
                                is_user_affirmed = is_affirmative_submit(curr_u_text)
                                if any(w in curr_u_lower for w in ['sommeil', 'sommet', 'soit', 'somet', 'sammit', 'submarino']):
                                    is_explicit_sub = True
                                    is_user_affirmed = True
                                f_cancel = bool(full_args.get('is_cancel'))

                                # The summary the patient approved wins over tool args and transcript parsing
                                for k, v in sum_slots.items():
                                    if v and str(v).lower() not in ['none', 'null', '-', '--']:
                                        full_args[k] = v
                                if sum_slots.get('user_concern'):
                                    full_args['message'] = sum_slots['user_concern']

                                # Mandatory fields check before calling submit_consultation_appointment
                                f_fn = bool(full_args.get('first_name') and full_args['first_name'].lower() not in ['', 'none', 'null', 'patient', 'user'])
                                f_city = bool(full_args.get('city') and len(str(full_args['city']).strip()) >= 2 and str(full_args['city']).lower() not in ['none', 'null', 'india', ''])
                                f_pin = booking_pin_ok(full_args.get('pincode'), self.session.booking_slots)
                                f_msg = bool(full_args.get('message') and len(full_args['message'].strip()) >= 2 and full_args['message'].lower() not in ['none', 'null', 'dental consultation appointment request', ''])
                                f_phone = booking_phone_ok(full_args.get('phone'), self.session.booking_slots)

                                # Already submitted and unchanged (e.g. the patient only ASKED 'is my appointment submitted?'):
                                # the consumed summary used to make this answer 'NOT submitted' and re-recite the summary
                                submitted_unchanged = bool(self.session.booking_slots.get("is_submitted")) and not bool(self.session.booking_slots.get("is_cancel")) \
                                    and not getattr(self.session, "slots_edited_after_submit", False)
                                if not f_cancel and submitted_unchanged:
                                    print("[GUARD] submit_appointment_booking on an already submitted, unchanged appointment -> already_submitted")
                                    res = {"status": "already_submitted", "message": "This appointment request is ALREADY successfully submitted and nothing has changed since. Do NOT submit again, do NOT say it is not submitted and do NOT recite the summary. Tell the patient in one short sentence that their appointment request is already submitted and our team will contact them soon."}
                                elif not f_cancel and not sum_slots:
                                    print("[GUARD] Gemini Live modelTurn submit without a valid review summary. Blocking.")
                                    res = {
                                        "status": "waiting_confirmation",
                                        "message": "NOT submitted. There is no valid review summary yet. If the 10-digit mobile number (starting with 6-9) or any other detail is missing or invalid, ask for it first. If the city does not match the pincode, confirm the city from the pincode first. NEVER repeat the same summary you just recited: fix the wrong detail, then recite the corrected summary and ask the patient to say 'submit' or 'cancel'."
                                    }
                                elif is_edit_request and not (is_explicit_sub or is_user_affirmed) and not f_cancel:
                                    print(f"[GUARD] Gemini Live attempted submit_appointment_booking while user requested edit without submitting ('{curr_u_text}'). Blocking submission.")
                                    self.session.booking_slots["is_submitted"] = False
                                    self.session.slots_edited_after_submit = True
                                    res = {
                                        "status": "edit_in_progress",
                                        "message": "User is updating/changing details. DO NOT submit yet! Ask for the updated detail, update summary, and wait for confirmation."
                                    }
                                elif not f_cancel and not (is_explicit_sub or is_user_affirmed):
                                    print(f"[GUARD] Gemini Live attempted premature submit_appointment_booking without user confirmation ('{curr_u_text}'). Blocking.")
                                    res = {
                                        "status": "waiting_confirmation",
                                        "message": "Appointment summary is prepared. Do NOT submit yet! Recite the full summary and ask patient to say 'submit' to confirm or 'cancel' to cancel."
                                    }
                                elif not f_cancel and not (f_fn and f_city and f_pin and f_msg and f_phone):
                                    missing_name = "phone"
                                    if not f_fn: missing_name = "patient name"
                                    elif not f_msg: missing_name = "dental concern"
                                    elif not f_city: missing_name = "city"
                                    elif not f_pin: missing_name = "6-digit area pincode"
                                    res = {
                                        "status": "error",
                                        "missing_field": missing_name,
                                        "message": f"Cannot submit appointment! The required field '{missing_name}' has not been provided yet. Ask patient to provide their {missing_name} first."
                                    }
                                else:
                                    res = await submit_consultation_appointment(full_args)
                                if res.get("status") == "success":
                                    self.session.booking_slots["is_submitted"] = True
                                    self.session.slots_edited_after_submit = False
                                    self.session.last_submit_turn_id = self.session.current_voice_turn_id
                                    self.consume_review_summary()
                                    if full_args.get("is_cancel"):
                                        self.session.booking_slots["is_cancel"] = True
                                        self.session.pending_cancellation = False
                                    else:
                                        self.session.booking_slots["is_cancel"] = False
                                    if isinstance(res.get("details"), dict):
                                        ret_id = res["details"].get("id") or res["details"].get("submission_id")
                                        if ret_id:
                                            self.session.booking_slots["submission_id"] = ret_id
                                            self.session.submitted_lead_id = ret_id
                                        if res["details"].get("godaddy_id"):
                                            self.session.booking_slots["godaddy_id"] = res["details"]["godaddy_id"]
                                        if res["details"].get("api_id"):
                                            self.session.booking_slots["api_id"] = res["details"]["api_id"]
                                    for k, v in full_args.items():
                                        if v is not None:
                                            if k in ('is_submitted', 'is_cancel', 'is_update'):
                                                pass  # set from the backend result above; this pre-submit copy (is_submitted=False) must not undo it
                                            elif isinstance(v, bool):
                                                self.session.booking_slots[k] = v
                                            else:
                                                self.session.booking_slots[k] = str(v)
                                    await self.send_json({
                                        "type": "sync_slots",
                                        "slots": self.session.get_frontend_slots(),
                                        "userProfession": getattr(self.session, "user_profession", "") or "",
                                    })
                                print(f"[INFO] Gemini Live modelTurn part invoked submit_appointment_booking with args: {full_args}, result: {res}")
                            elif (func_name == "find_nearest_dentists" and self.session.booking_slots.get("country_code") == "IN"
                                  and not self.session.consultation_declined):
                                pin_val = re.sub(r"\D", "", self._ascii_digits(str(args.get("pincode") or "")))
                                if not pin_val and self.session.booking_slots.get("pincode"):
                                    pin_val = self.session.booking_slots.get("pincode")

                                actual_pincode = self.session.booking_slots.get("pincode", "")
                                curr_u_text = str(getattr(self.session, "current_user_transcription", "") or "")
                                latest_typed = str(getattr(self.session, "latest_typed_user_text", "") or "")
                                user_spoke_pin = bool(pin_val and len(pin_val) == 6 and pin_val.isdigit() and (pin_val in curr_u_text or pin_val in latest_typed))

                                from voice_agent.services.dentist_service import validate_pincode_online, get_pincode_city_info
                                is_valid_pin, detected_pin_city, pin_err = await asyncio.to_thread(validate_pincode_online, pin_val)
                                city_info = (await asyncio.to_thread(get_pincode_city_info, pin_val)) if is_valid_pin else {}
                                canonical_city = city_info.get("canonical_city") or detected_pin_city or ""
                                display_city = city_info.get("display_city") or detected_pin_city or ""
                                sub_area = city_info.get("area") or ""

                                if not is_valid_pin:
                                    print(f"[WARN] Gemini Live modelTurn part rejected invalid/unregistered pincode '{pin_val}': {pin_err}")
                                elif self.begin_residence_change(pin_val, canonical_city, display_city, sub_area):
                                    pass
                                elif not getattr(self.session, "city_pincode_locked", False) and not self.session.booking_slots.get("city"):
                                    if getattr(self.session, "pending_city", None) and (not user_spoke_pin or getattr(self.session, "pending_pincode", "") == pin_val):
                                        self.session.booking_slots["city"] = self.session.pending_city
                                        self.session.booking_slots["pincode"] = pin_val
                                        if getattr(self.session, "pending_area", None):
                                            self.session.booking_slots["area"] = self.session.pending_area
                                        self.session.city_pincode_locked = True
                                        self.session.city_confirm_needed = False
                                        self.session.pending_city = None
                                        self.session.pending_display_city = None
                                        self.session.pending_area = None
                                        self.session.pending_pincode = None
                                        self.session.asking_for_field = "doctor_selection"
                                        offset_val = int(args.get("offset") or 0)
                                        from voice_agent.services.dentist_service import get_nearest_dentists
                                        dentists_slice, total_count, next_offset = await asyncio.to_thread(get_nearest_dentists, pin_val, offset_val, 3)
                                        self.session.recommended_dentists = dentists_slice
                                        self.session.recommended_dentists_spoken = True
                                        self.session.doctor_guidance_asked = True
                                        self.session.dentist_page_offset = offset_val
                                        self.session.last_recommended_pincode = pin_val
                                        print(f"[INFO] Gemini Live modelTurn part confirmed city for pin: {pin_val}, found {len(dentists_slice)} dentists")
                                    else:
                                        self.session.pending_pincode = pin_val
                                        self.session.pending_city = canonical_city
                                        self.session.pending_display_city = display_city
                                        self.session.pending_area = sub_area
                                        self.session.city_confirm_needed = True
                                        self.session.asking_for_field = "city_confirmation"
                                        print(f"[INFO] Gemini Live modelTurn part paused for city confirmation: {pin_val} -> {display_city} (canonical: {canonical_city})")
                                else:
                                    if user_spoke_pin and not actual_pincode:
                                        self.session.booking_slots["pincode"] = pin_val
                                    offset_val = int(args.get("offset") or 0)
                                    from voice_agent.services.dentist_service import get_nearest_dentists
                                    dentists_slice, total_count, next_offset = await asyncio.to_thread(get_nearest_dentists, pin_val, offset_val, 3)
                                    self.session.recommended_dentists = dentists_slice
                                    self.session.recommended_dentists_spoken = True
                                    self.session.doctor_guidance_asked = True
                                    self.session.dentist_page_offset = offset_val
                                    self.session.last_recommended_pincode = pin_val
                                    print(f"[INFO] Gemini Live modelTurn part invoked find_nearest_dentists for pin: {pin_val}, offset: {offset_val}, found: {len(dentists_slice)}")

                        if "text" in part and part["text"]:
                            raw_txt = part["text"]
                            bot_chunk = re.sub(r"\d{1,2}:\d{2}(:\d{2})?(\.\d+)?\s*-->\s*\d{1,2}:\d{2}(:\d{2})?(\.\d+)?", "", raw_txt)
                            bot_chunk = re.sub(r"^\s*\d{1,2}:\d{2}(:\d{2})?\s*$", "", bot_chunk)
                            if bot_chunk and bot_chunk not in self.session.full_bot_reply:
                                self.session.full_bot_reply += bot_chunk
                                self.session.display_str += bot_chunk
                                if not getattr(self.session, "pending_summary_card", "") and not self._hold_audio_until_country_check():
                                    best_tag = detect_best_tag(self.session.latest_typed_user_text, self.session.display_str)
                                    await self.send_json({
                                        "type": "bot_text_chunk",
                                        "text": bot_chunk,
                                        "tag": best_tag,
                                        "turnId": self.session.current_voice_turn_id
                                    })

                        if "inlineData" in part:
                            self._track_live_decline(allow_short=True)
                            if muted_turn == self.session.current_voice_turn_id:
                                continue
                            incoming_pcm = base64.b64decode(part["inlineData"]["data"])
                            if self._booking_in_progress():
                                # Native captions can finish ahead of the sound. Allow time for the whole
                                # script, and stop a runaway audio tail even if the captions look normal.
                                script = booking_script[1] if booking_script and booking_script[0] == self.session.current_voice_turn_id else ""
                                words = max(len(script.split()), len(self.session.full_bot_reply.split()))
                                audio_end = len(self.session.assistant_audio_buffer) + len(incoming_pcm)
                                if words and audio_end > max(caption_audio_offset + 35 * 48000, (15 + 2 * words) * 48000):
                                    muted_turn = self.session.current_voice_turn_id
                                    self.session.live_pcm_buffer.clear()
                                    await self.send_json({"type": "stop_booking_audio", "text": self.session.display_str})
                                    continue
                            self.session.live_pcm_buffer.extend(incoming_pcm)
                            self.session.assistant_audio_buffer.extend(incoming_pcm)
                            
                        # Stream audio chunks with smooth buffer alignment (9600 bytes = 200ms of 24kHz 16-bit PCM)
                        if len(self.session.live_pcm_buffer) >= 9600 and not self._hold_audio_until_country_check():
                            await self._flush_live_audio()
                
                is_turn_finished = server_content.get("turnComplete") or server_content.get("generationComplete")
                if (server_content.get("generationComplete") and not server_content.get("turnComplete")
                        and self._booking_in_progress()
                        and len(self.session.full_bot_reply.split()) <= 3):
                    # A short opening caption can be followed by more output before turnComplete.
                    continue
                if is_turn_finished:
                    if (not self.session.assistant_audio_buffer and not self.session.full_bot_reply
                            and not self.session.live_pcm_buffer and not getattr(self.session, "awaiting_correction_reply", False)):
                        muted_turn = None
                        booking_script = None
                        caption_audio_offset = 0
                        continue
                    await self.send_json({"type": "user_speaking_status", "is_speaking": False})
                    ios_debug_log(self.session, "srv_turn_complete")
                    country_question = ""
                    spoken_reply = self.session.full_bot_reply.strip()
                    if (not self.session.consultation_declined and not self.session.booking_slots.get("country_code")
                            and any(word in spoken_reply.casefold() for word in self.PINCODE_WORDS)):
                        country_question = self._ask_country()["say_now"]
                        self.session.full_bot_reply = country_question
                        self.session.live_pcm_buffer.clear()
                        self.session.assistant_audio_buffer.clear()
                    else:
                        self._track_consultation_offer(spoken_reply)
                    await self._flush_live_audio()
                    self.session.live_pcm_buffer.clear()
                    
                    current_assistant_audio = bytes(self.session.assistant_audio_buffer)
                    self.session.assistant_audio_buffer = bytearray()
                    
                    voice_transcript_turn = None if self.session.latest_typed_user_text else self.session.current_voice_turn_id
                    user_text = self.session.latest_typed_user_text or ""
                    if not user_text and self.session.user_transcription_task:
                        try:
                            user_text = await asyncio.wait_for(asyncio.shield(self.session.user_transcription_task), timeout=0.6)
                        except Exception:
                            if self.session.user_transcription_task.done():
                                try:
                                    user_text = self.session.user_transcription_task.result()
                                except Exception:
                                    pass
                    if not user_text:
                        user_text = self.session.current_user_transcription or ""
                    # Frontend control prompts (greeting / reconnect / silence nudge) are not the patient's words.
                    # Treating them as speech made the reconnect message ("...appointment is already submitted")
                    # count as "submit" and re-submit (even un-cancel) the previous booking.
                    if user_text.strip().startswith("SYSTEM INSTRUCTION"):
                        user_text = ""
                    self._track_reply_language(spoken_reply, user_text)
                    # The patient's own sentence has the last word: it unlocks a call stuck in an earlier language
                    self._track_patient_language(user_text)

                    bot_text_to_send = self.session.full_bot_reply or ""
                    clean_text = clean_assistant_text(bot_text_to_send) if bot_text_to_send else ""


                    # 🚨 Track profession inquiry without destructive text stripping
                    was_prof_already_asked = getattr(self.session, "profession_asked", False)
                    prof_re_patterns = [
                        r"(?:profession|for work|do for work|regarding your work|about your work)",
                        r"(?:તમે શું કામ કરો છો|તમારો વ્યવસાય|પ્રોફેશન|કામ કરો છો)",
                        r"(?:आप क्या काम करते हैं|आपका पेशा|प्रोफेशन|काम करते हैं|काम करती हैं)"
                    ]
                    if not was_prof_already_asked and clean_text:
                        for pat in prof_re_patterns:
                            if re.search(pat, clean_text, flags=re.IGNORECASE):
                                self.session.profession_asked = True
                                break
                    if getattr(self.session, "consultation_agreed", False) or self.session.booking_slots.get("city"):
                        self.session.profession_asked = True
                    from voice_agent.ai.conversation_manager import text_asks_profession
                    if text_asks_profession(clean_text):
                        self.session.profession_done = True
                        self.session.profession_prompt_pending = False
                    
                    if getattr(self, 'conversation_manager', None):
                        # Worker thread: slot parsing can hit the postal/dentist APIs (blocking requests), which
                        # otherwise froze the event loop - and every caller's audio - for up to a second or more
                        if user_text and user_text != "Message":
                            await asyncio.to_thread(
                                self.conversation_manager.update_session_memory, user_text, self.session.latest_client_history,
                                voice_transcript_turn=voice_transcript_turn,
                            )
                        if clean_text:
                            temp_h = list(self.session.latest_client_history or []) + [{"role": "model", "parts": [{"text": clean_text}]}]
                            await asyncio.to_thread(
                                self.conversation_manager.update_session_memory, "", temp_h,
                                voice_transcript_turn=voice_transcript_turn,
                            )
                            if (not self.session.booking_slots.get("country_code")
                                    and self.conversation_manager._COUNTRY_ASK_RE.search(clean_text)):
                                self.session.asking_for_field = "country"
                    # Gemini spoke the dentist list prepared at the city confirmation -> lock city, record dentists
                    self.sync_pending_dentists_after_turn(clean_text)
                    self.track_pincode_request(clean_text)

                    field = self.session.asking_for_field
                    audio_contact_turn = voice_transcript_turn is not None and (
                        field in ("country", "intl_postal", "intl_city", "intl_city_confirm")
                        or self.session.intl_location_handled_turn == voice_transcript_turn
                        or (cu.is_international(self.session.booking_slots)
                            and (field == "phone" or getattr(self.session, "review_prepared_turn", None) == voice_transcript_turn))
                    )

                    # A contact answer cannot also authorize a submission or edit through its caption.
                    curr_u_l = "" if audio_contact_turn else (user_text or "").lower().strip()
                    user_is_editing = any(ew in curr_u_l for ew in [
                        'change', 'update', 'edit', 'instead', 'no my', 'no, my', 'spelling', 'mistake',
                        'wrong', 'incorrect', 'ખોટું', 'ખોટો', 'ખોટી', 'ખોટા', 'ખોટો છે', 'ખોટી છે', 'ખોટું છે',
                        'બદલ', 'બદલો', 'બદલવો', 'બદલવી', 'બદલવું', 'બદલવા', 'સુધાર', 'સુધારો', 'સુધારવો', 'સુધારવી', 'સુધારવું',
                        'ફેરફાર', 'ચેન્જ', 'ચેંજ', 'ચેંન્જ', 'અપડેટ', 'गलत', 'बदल', 'बदलो', 'बदलना', 'बदल दीजिए', 'बदल दो',
                        'सुधार', 'सुधारो', 'सुधारना', 'खो तो', 'खोटो', 'खोता', 'खोती', 'अपडेट', 'badlo', 'badlav', 'sudharo'
                    ])
                    if user_is_editing and (self.session.booking_slots.get("is_submitted") or getattr(self.session, "submitted_lead_id", None)):
                        self.session.booking_slots["is_submitted"] = False
                        self.session.slots_edited_after_submit = True

                    turn_lang = self._voice_lang().split("-")[0]

                    # A turn that answers our own correction note must not trigger another note (no correction loops)
                    is_correction_reply = getattr(self.session, "awaiting_correction_reply", False)
                    self.session.awaiting_correction_reply = False
                    correction_note = None
                    if (not is_correction_reply and self.session.pending_intl_city
                            and voice_transcript_turn is not None
                            and self.session.intl_location_handled_turn != voice_transcript_turn):
                        slots = self.session.booking_slots
                        confirmation = cu.intl_text(
                            "confirm_city", turn_lang, slots["country_code"],
                            postal=slots["pincode"], city=self.session.pending_intl_city,
                        ).rstrip("?").casefold()
                        asked_phone = LIVE_PHONE_QUESTION.search(clean_text)
                        if asked_phone or confirmation in clean_text.casefold():
                            next_reply = (
                                "If the tool saves the city, wait for the mobile number you already asked for."
                                if asked_phone else "If the tool saves the city, ask for the mobile number using its 'say_now'."
                            )
                            correction_note = (
                                "[BACKEND NOTE - do not read aloud.] The city is still pending on the server. "
                                + LIVE_CITY_CONFIRMATION + " Use the patient's preceding live audio answer. "
                                + next_reply + " If you are unsure, ask the tool for the city question."
                            )

                    # Template placeholders spoken as if real ("Dr. [Name 1], Dr. [Name 2]"): make Riya fetch the real dentists
                    if not is_correction_reply and not cu.is_international(self.session.booking_slots) and re.search(r"\[(?:name|doctor|નામ|नाम)\s*\d", clean_text or "", re.IGNORECASE):
                        pin_for_lookup = self.session.booking_slots.get("pincode") or getattr(self.session, "pending_pincode", "") or ""
                        correction_note = (
                            "[BACKEND NOTE - not spoken by the patient. Do not read this note aloud.] You just said placeholder "
                            "doctor names like '[Name 1]' instead of real names. Briefly apologise, call find_nearest_dentists"
                            f"{' with pincode ' + pin_for_lookup if pin_for_lookup else ''} now, and speak ONLY the real doctor names it "
                            "returns. If it returns none, say we will have our team guide them."
                        )

                    # ⚡ Review summary = the single source of truth for submission ⚡
                    # Only a summary whose every field is valid is remembered; submit sends exactly that summary.
                    summary_slots = extract_slots_from_review_summary(clean_text or bot_text_to_send)
                    is_review_summary = bool(summary_slots) and is_submit_review_summary(clean_text or bot_text_to_send)
                    if not is_review_summary:
                        # A normal reply that merely mentions details must never fill the booking: the extractor turned
                        # Riya's dentist list into a "chosen" doctor and her "you live in Surat, right?" into a confirmed city
                        summary_slots = {}
                    summary_problem = None
                    bad_summary_phone = ""
                    prepared_now = getattr(self.session, "review_prepared_turn", None) == self.session.current_voice_turn_id \
                        and bool(self.session.last_review_summary_slots)
                    if is_review_summary and prepared_now:
                        # Checked by prepare_review_summary before Riya spoke it; the transcript of her speech may differ
                        summary_slots = dict(self.session.last_review_summary_slots)
                    elif is_review_summary and cu.is_international(self.session.booking_slots):
                        summary_problem = "international_review"
                        summary_slots = {}
                    elif is_review_summary:
                        merged_for_check = {
                            "user_name": self.session.user_name,
                            "user_concern": self.session.user_concern,
                            **{k: v for k, v in self.session.booking_slots.items() if k != "phone"},
                            **summary_slots,
                        }
                        summary_problem = get_review_summary_problem(merged_for_check)
                        # Phone must be one the patient actually said: Riya invents a number when she did not hear it clearly
                        if not summary_problem and not cu.is_international(self.session.booking_slots):
                            sum_phone = normalize_mobile(merged_for_check.get("phone")) or ""
                            said = [text for role, text in self.session.transcript_history if role == "user"] + [user_text or ""]
                            said_digits = ["".join(filter(str.isdigit, self._ascii_digits(s))) for s in said]
                            # The patient's transcript decides the number: a 12-digit answer is never a mobile, and a
                            # summary with a number other than the one the patient clearly said is wrong
                            t_status, t_phone = phone_from_user_turns(said, merged_for_check.get("pincode"))
                            if t_status == "wrong_length":
                                summary_problem = "phone_invalid"
                                bad_summary_phone = t_phone
                            elif t_status == "ok" and sum_phone and sum_phone != t_phone:
                                summary_problem = "phone_mismatch"
                                bad_summary_phone = f"{sum_phone}|{t_phone}"
                            else:
                                # Spoken Gujarati/Hindi number words are transcribed only partly ("O Ganeshi ... 84 26 52 99"
                                # for 79 84 26 52 99), so a run of 4+ of the patient's digits inside the number counts as said
                                heard = any(sum_phone in d or (len(d) >= 4 and d in sum_phone) for d in said_digits)
                                if sum_phone and not heard:
                                    summary_problem = "phone_unheard"
                                    bad_summary_phone = sum_phone
                        # City must belong to the pincode (a summary said "Surat" with Rajkot's 360001)
                        sum_pin = "".join(filter(str.isdigit, str(merged_for_check.get("pincode") or "")))
                        sum_city = str(merged_for_check.get("city") or "").strip().lower()
                        if not summary_problem and len(sum_pin) == 6 and sum_city and not cu.is_international(self.session.booking_slots):
                            from voice_agent.services.dentist_service import get_pincode_canonical_city
                            pin_city = await asyncio.to_thread(get_pincode_canonical_city, sum_pin)
                            if pin_city and pin_city.lower() not in sum_city and sum_city not in pin_city.lower():
                                summary_problem = "city_mismatch"
                                bad_summary_phone = f"{sum_pin}|{pin_city}"
                    if summary_slots.get("phone") and not booking_phone_ok(summary_slots["phone"], self.session.booking_slots):
                        # An invalid or placeholder phone never reaches the booking slots
                        bad_summary_phone = summary_slots.pop("phone")
                    if is_review_summary:
                        if summary_problem:
                            self.session.last_review_summary_slots = {}
                            self.session.last_review_summary_text = ""
                            if summary_problem in ("phone_invalid", "phone_missing", "phone_unheard"):
                                self.session.asking_for_field = "phone"
                            if summary_problem == "city_mismatch":
                                self.session.asking_for_field = "city_confirmation"
                            if summary_problem == "phone_mismatch":
                                self.session.booking_slots["phone"] = bad_summary_phone.partition("|")[2]
                                summary_slots.pop("phone", None)  # the wrong spoken number never reaches the slots
                            if summary_problem == "international_review":
                                correction_note = "[BACKEND NOTE - do not speak this note.] Call prepare_review_summary and speak only the text it returns."
                            else:
                                correction_note = build_summary_correction_note(summary_problem, bad_summary_phone)
                            print(f"[SUMMARY-INVALID] Review summary rejected ({summary_problem}); asking Gemini to correct it.")
                        else:
                            self.session.last_review_summary_slots = dict(summary_slots)
                            self.session.last_review_summary_text = clean_text or bot_text_to_send

                    if summary_slots:

                        # Canonical city integrity: ensure city slot is strictly the canonical city (e.g. Surat, never Sayan)
                        active_pin = summary_slots.get("pincode") or self.session.booking_slots.get("pincode")
                        if active_pin and not cu.is_international(self.session.booking_slots):
                            from voice_agent.services.dentist_service import get_pincode_canonical_city
                            c_pin = await asyncio.to_thread(get_pincode_canonical_city, active_pin)
                            if c_pin:
                                summary_slots["city"] = c_pin
                        elif not cu.is_international(self.session.booking_slots) and summary_slots.get("city") and "," in str(summary_slots["city"]):
                            summary_slots["city"] = str(summary_slots["city"]).split(",")[-1].strip()

                        for k, v in summary_slots.items():
                            if v and str(v).lower() not in ["none", "null", "-", "--"]:
                                old_v = self.session.booking_slots.get(k)
                                if old_v and str(old_v).strip() != str(v).strip():
                                    if self.session.booking_slots.get("is_submitted") or getattr(self.session, "submitted_lead_id", None):
                                        self.session.booking_slots["is_submitted"] = False
                                        self.session.slots_edited_after_submit = True
                                self.session.booking_slots[k] = v
                        if summary_slots.get("user_name"):
                            self.session.user_name = summary_slots["user_name"]
                            u_p = summary_slots["user_name"].split()
                            self.session.booking_slots["first_name"] = u_p[0]
                            self.session.booking_slots["last_name"] = " ".join(u_p[1:]) if len(u_p) > 1 else "-"
                        if summary_slots.get("user_concern") or summary_slots.get("message"):
                            self.session.user_concern = summary_slots.get("user_concern") or summary_slots.get("message")
                            self.session.booking_slots["message"] = self.session.user_concern
                        if not self.session.booking_slots.get("message") and self.session.user_concern:
                            self.session.booking_slots["message"] = self.session.user_concern
                        # Verify doctor-city consistency
                        if self.session.booking_slots.get("doctor_name") and self.session.booking_slots.get("city"):
                            try:
                                from voice_agent.services.appointment_service import is_matched_doctor
                                matched = self._match_doctor(self.session.booking_slots["doctor_name"], city=self.session.booking_slots.get("clinic_city") or self.session.booking_slots.get("city"))
                                if not matched:
                                    matched = self._match_doctor(self.session.booking_slots["doctor_name"], city=None)
                                if matched:
                                    self.session.booking_slots["doctor_name"] = matched
                                else:
                                    self.session.booking_slots["doctor_name"] = ""
                            except Exception:
                                pass
                        await self.send_json({
                            "type": "sync_slots",
                            "slots": self.session.get_frontend_slots(),
                            "userProfession": getattr(self.session, "user_profession", "") or "",
                        })

                    # ⚡ Check for Step 3.5 Compulsory Single-Message City Confirmation Turn ⚡
                    if getattr(self.session, "city_confirm_needed", False):
                        self.session.city_confirm_needed = False
                        from voice_agent.services.dentist_service import format_city_confirm_speech
                        user_lang = turn_lang
                        p_pin = getattr(self.session, "pending_pincode", "") or self.session.booking_slots.get("pincode", "")
                        p_cit = getattr(self.session, "pending_display_city", "") or getattr(self.session, "pending_city", "") or self.session.booking_slots.get("city", "")
                        intercepted_msg = format_city_confirm_speech(p_pin, p_cit, user_lang)
                        if p_pin and p_cit and (not city_caption or city_caption[0] != self.session.current_voice_turn_id):
                            city_caption = (self.session.current_voice_turn_id, intercepted_msg)
                        self.session.asking_for_field = "city_confirmation"
                        if not clean_text or clean_text == "...":
                            clean_text = intercepted_msg
                            await self.send_json({
                                "type": "bot_text_chunk",
                                "text": intercepted_msg,
                                "tag": None,
                                "turnId": self.session.current_voice_turn_id
                            })

                    # ⚡ Check for Travel Booking Turn (e.g. Mumbai resident booking in Surat) ⚡
                    elif getattr(self.session, "is_travel_booking_turn", False):
                        from voice_agent.services.dentist_service import format_travel_dentists_speech_text, get_nearest_dentists_for_travel
                        user_lang = turn_lang
                        r_cit = self.session.booking_slots.get("city", "") or getattr(self.session, 'pending_city', '')
                        r_pin = self.session.booking_slots.get("pincode", "") or getattr(self.session, 'pending_pincode', '')
                        t_dest = getattr(self.session, "travel_destination_city", "") or self.session.booking_slots.get("clinic_city", "")
                        t_docs = getattr(self.session, "recommended_dentists", [])
                        if not t_docs:
                            t_docs = await asyncio.to_thread(get_nearest_dentists_for_travel, r_pin, r_cit, t_dest)
                            self.session.recommended_dentists = t_docs
                        intercepted_msg = format_travel_dentists_speech_text(t_docs, r_cit, t_dest, user_lang)
                        self.session.is_travel_booking_turn = False
                        self.session.asking_for_field = "doctor_selection"
                        self.session.recommended_dentists_spoken = True
                        # Gemini has already spoken its reply by turnComplete. Appending a second, different dentist
                        # list here showed two answers (often in another language) for one question, so only fill
                        # in when Gemini produced nothing.
                        if not clean_text or clean_text == "...":
                            clean_text = intercepted_msg
                            await self.send_json({
                                "type": "bot_text_chunk",
                                "text": intercepted_msg,
                                "tag": None,
                                "turnId": self.session.current_voice_turn_id
                            })

                    # (An invalid review summary is handled above: Gemini is asked to speak the correction itself
                    # instead of the server appending a second, silent bubble in a guessed language.)

                    # ⚡ Fast-path submission / cancellation in Voice Mode ⚡
                    bot_reply_lower = (self.session.full_bot_reply or "").lower()
                    clean_reply_lower = (clean_text or "").lower()
                    # Submit/cancel only ever happens in reply to something the patient actually said, and an
                    # already-cancelled booking is not cancelled again every time Riya mentions the cancellation
                    real_user_turn = bool(user_text.strip()) and not audio_contact_turn and not (
                        self.session.consultation_declined and not self.session.booking_slots.get("is_submitted")
                    )
                    # Explicit "re-submit / submit again" may reuse the last submitted summary (a plain "yes" may not).
                    # Edits produce a fresh summary anyway, which the patient then confirms with "submit".
                    if real_user_turn and not self.session.last_review_summary_slots and getattr(self.session, "last_consumed_summary_slots", None) \
                            and re.search(r"(re-?submit|submit again|dobara|fir se|phir se|फिर से|दोबारा|ફરીથી|ફરી થી|pharithi|farithi)", user_text, re.IGNORECASE):
                        self.session.last_review_summary_slots = dict(self.session.last_consumed_summary_slots)
                        self.session.slots_edited_after_submit = True
                    already_cancelled = bool(self.session.booking_slots.get("is_cancel")) and bool(self.session.booking_slots.get("is_submitted")) \
                                        and not getattr(self.session, "slots_edited_after_submit", False)
                    if already_cancelled:
                        # The cancel request is fulfilled; a leftover flag re-cancelled on a later turn
                        self.session.pending_cancellation = False
                    is_cancel_req = real_user_turn and not already_cancelled and (
                                    is_cancel_submit(user_text, self.session) or
                                    is_cancel_response_text(bot_reply_lower) or
                                    is_cancel_response_text(clean_reply_lower) or
                                    bool(getattr(self.session, "pending_cancellation", False)))
                    is_model_confirmed = is_submit_response_text(bot_reply_lower) or any(w in bot_reply_lower for w in ["successfully submitted", "appointment request has been", "appointment has been submitted", "સફળતાપૂર્વક સબમિટ", "સબમિટ થઈ ગઈ છે", "સબમિટ કરવામાં આવી", "सफलतापूर्वक सबमिट", "सबमिट हो गई"])
                    is_user_affirmed = is_affirmative_submit(user_text)
                    is_explicit_sub = is_explicit_submit_command(user_text) or any(w in (user_text or "").lower() for w in ['sommeil', 'sommet', 'soit', 'somet', 'sammit', 'submarino'])
                    has_existing_lead = bool(self.session.booking_slots.get("submission_id") or getattr(self.session, "submitted_lead_id", None))

                    can_submit_booking = (not self.session.booking_slots.get("is_submitted")) or getattr(self.session, "slots_edited_after_submit", False) or (has_existing_lead and (is_explicit_sub or is_user_affirmed))

                    should_submit = real_user_turn and (is_cancel_req or
                                    ((is_model_confirmed or is_user_affirmed or is_explicit_sub) and can_submit_booking))
                    # The submit_appointment_booking tool may already have submitted during this same turn
                    if getattr(self.session, "last_submit_turn_id", None) == self.session.current_voice_turn_id:
                        should_submit = False

                    # Defaults for the confirmation guard below (it previously raised NameError when should_submit was False)
                    _bs = self.session.booking_slots
                    has_fn = bool(_bs.get("first_name") and str(_bs["first_name"]).lower() not in ["", "none", "null", "patient", "user"])
                    has_city = bool(_bs.get("city") and len(str(_bs["city"]).strip()) >= 2 and str(_bs["city"]).lower() not in ["none", "null", "india", ""])
                    has_msg = bool((_bs.get("message") or self.session.user_concern or "").strip())
                    has_pin = booking_pin_ok(_bs.get("pincode"), _bs)

                    submitted_this_turn = False
                    if should_submit:
                        # The patient says "submit" to the summary they just heard, so the last VALID review summary
                        # is the source of truth: its values win over anything the server parsed from transcripts.
                        confirmed_slots = dict(getattr(self.session, "last_review_summary_slots", {}) or {})
                        slots_to_send = dict(self.session.booking_slots)
                        if self.session.user_name:
                            u_parts = self.session.user_name.split()
                            slots_to_send["first_name"] = u_parts[0]
                            slots_to_send["last_name"] = " ".join(u_parts[1:]) if len(u_parts) > 1 else "-"
                        if self.session.user_concern:
                            slots_to_send["message"] = self.session.user_concern
                        if not self.session.booking_slots.get("message") and self.session.user_concern:
                            self.session.booking_slots["message"] = self.session.user_concern
                        for k, v in confirmed_slots.items():
                            if v and str(v).lower() not in ["none", "null", "-", "--"]:
                                slots_to_send[k] = v
                        if confirmed_slots.get("user_concern"):
                            slots_to_send["message"] = confirmed_slots["user_concern"]

                        if slots_to_send.get("doctor_name"):
                            try:
                                from voice_agent.services.appointment_service import is_matched_doctor
                                matched = self._match_doctor(slots_to_send["doctor_name"], city=slots_to_send.get("city"))
                                if not matched:
                                    matched = self._match_doctor(slots_to_send["doctor_name"], city=None)
                                if matched:
                                    slots_to_send["doctor_name"] = matched
                                    self.session.booking_slots["doctor_name"] = matched
                                else:
                                    slots_to_send["doctor_name"] = ""
                                    self.session.booking_slots["doctor_name"] = ""
                            except Exception:
                                pass
                        
                        has_fn = bool(slots_to_send.get("first_name") and slots_to_send["first_name"].lower() not in ["", "none", "null", "patient", "user"])
                        has_city = bool(slots_to_send.get("city") and len(str(slots_to_send["city"]).strip()) >= 2 and str(slots_to_send["city"]).lower() not in ["none", "null", "india", ""])
                        has_msg = bool(slots_to_send.get("message") and len(slots_to_send["message"].strip()) >= 2)
                        has_pin = booking_pin_ok(slots_to_send.get("pincode"), self.session.booking_slots)
                        has_phone = booking_phone_ok(slots_to_send.get("phone"), self.session.booking_slots)

                        if is_cancel_req or (confirmed_slots and has_fn and has_city and has_pin and has_msg and has_phone):
                            sub_id = self.session.booking_slots.get("submission_id") or getattr(self.session, "submitted_lead_id", None)
                            slots_to_send["is_cancel"] = is_cancel_req
                            slots_to_send["is_update"] = bool(sub_id) or bool(self.session.booking_slots.get("is_submitted")) or bool(getattr(self.session, "slots_edited_after_submit", False))
                            slots_to_send["submission_id"] = sub_id
                            slots_to_send["id"] = sub_id
                            if self.session.booking_slots.get("old_phone"):
                                slots_to_send["old_phone"] = self.session.booking_slots.get("old_phone")
                            if self.session.booking_slots.get("godaddy_id"):
                                slots_to_send["godaddy_id"] = self.session.booking_slots.get("godaddy_id")
                            if self.session.booking_slots.get("api_id"):
                                slots_to_send["api_id"] = self.session.booking_slots.get("api_id")
                            await self.send_json({"type": "status_update", "status": "cancelling" if is_cancel_req else "submitting"})
                            res = await submit_consultation_appointment(slots_to_send)
                            if res.get("status") == "success":
                                submitted_this_turn = True
                                self.session.booking_slots["is_submitted"] = True
                                self.session.slots_edited_after_submit = False
                                self.session.last_submit_turn_id = self.session.current_voice_turn_id
                                self.consume_review_summary()
                                if is_cancel_req:
                                    self.session.booking_slots["is_cancel"] = True
                                    self.session.pending_cancellation = False
                                    self.session.consultation_declined = True
                                    self.session.asking_for_field = None
                                else:
                                    self.session.booking_slots["is_cancel"] = False
                                if isinstance(res.get("details"), dict):
                                    ret_id = res["details"].get("id") or res["details"].get("submission_id")
                                    if ret_id:
                                        self.session.booking_slots["submission_id"] = ret_id
                                        self.session.submitted_lead_id = ret_id
                                    if res["details"].get("godaddy_id"):
                                        self.session.booking_slots["godaddy_id"] = res["details"]["godaddy_id"]
                                    if res["details"].get("api_id"):
                                        self.session.booking_slots["api_id"] = res["details"]["api_id"]
                                for k, v in slots_to_send.items():
                                    if v is not None:
                                        if k in ('is_submitted', 'is_cancel', 'is_update'):
                                            pass  # set from the backend result above; this pre-submit copy (is_submitted=False) must not undo it
                                        elif isinstance(v, bool):
                                            self.session.booking_slots[k] = v
                                        else:
                                            self.session.booking_slots[k] = str(v)
                                await self.send_json({
                                    "type": "sync_slots",
                                    "slots": self.session.get_frontend_slots(),
                                    "userProfession": getattr(self.session, "user_profession", "") or "",
                                })
                                act_type = "cancelled" if is_cancel_req else ("updated" if slots_to_send["is_update"] else "submitted")
                                print(f"[INFO] Fast-path appointment {act_type} in Voice Mode: {slots_to_send}")

                    # ⚡ Patient asked to submit / Gemini claimed "submitted", but nothing valid was submitted ⚡
                    # Gemini already spoke its reply, so it corrects itself out loud (same voice, same language)
                    # instead of the server appending a silent text bubble.
                    if real_user_turn and not is_cancel_req and not submitted_this_turn and correction_note is None and \
                            getattr(self.session, "last_submit_turn_id", None) != self.session.current_voice_turn_id:
                        gemini_claimed_submitted = (not self.session.booking_slots.get("is_submitted") or getattr(self.session, "slots_edited_after_submit", False)) and (
                            is_submit_response_text(clean_text) or any(w in clean_text.lower() for w in ["સફળતાપૂર્વક સબમિટ", "સબમિટ થઈ ગઈ છે", "સબમિટ કરવામાં આવી", "सफलतापूर्वक सबमिट", "सबमिट हो गई", "successfully submitted"])
                        )
                        # Only when Riya claims it was submitted. A "submit"/"book it" before a valid summary needs no note:
                        # nothing gets submitted and Riya is already asking for what is missing (a note only doubled her question)
                        if gemini_claimed_submitted:
                            check_slots = {
                                "user_name": self.session.user_name,
                                "user_concern": self.session.user_concern,
                                **self.session.booking_slots,
                                **(getattr(self.session, "last_review_summary_slots", {}) or {}),
                            }
                            missing = get_review_summary_problem(check_slots)
                            if missing in ("phone_invalid", "phone_missing"):
                                self.session.asking_for_field = "phone"
                            correction_note = build_summary_correction_note(missing or "not_submitted", check_slots.get("phone") or "")
                            print(f"[SUBMIT-BLOCKED] No valid review summary to submit ({missing or 'summary not confirmed'}); asking Gemini to correct.")

                    # Submitted / cancelled this turn but Riya did not ask the profession question (the server-side
                    # submit paths never told her to): have her ask ONLY that question now - once per conversation
                    submit_done_now = getattr(self.session, "last_submit_turn_id", None) == self.session.current_voice_turn_id
                    if submit_done_now and correction_note is None and not is_correction_reply \
                            and self.session.booking_slots.get("is_submitted") \
                            and not getattr(self.session, "profession_done", False) \
                            and not getattr(self.session, "user_profession", "") \
                            and not text_asks_profession(clean_text):
                        from voice_agent.ai.conversation_manager import profession_question_text
                        correction_note = (
                            "[BACKEND NOTE - not spoken by the patient. Do not read this note aloud.] The appointment request is "
                            "done. Now ask ONLY this one question, in the patient's language, nothing before or after it: "
                            f"'{profession_question_text(self._voice_lang())}'"
                        )
                        self.session.profession_done = True  # asked exactly once, never again
                        print("[PROFESSION] not asked after submit -> asking Riya to ask it now")

                    if len(current_assistant_audio) > 0 or len(clean_text) > 0:
                        final_tag, new_pending = detect_best_tag_with_fallback(
                            user_text, clean_text or "...", self.session.pending_action_tag
                        )
                        self.session.pending_action_tag = new_pending
                        # Summary turn: the full summary card is already on screen, so Riya's spoken short version of it
                        # is neither shown again nor saved twice in the transcript
                        summary_card = getattr(self.session, "pending_summary_card", "") or ""
                        self.session.pending_summary_card = ""
                        # Both tools already provide the exact spoken city question.
                        # Use it to finalize the caption even if Live sends only its first word.
                        caption = city_caption[1] if city_caption and city_caption[0] == self.session.current_voice_turn_id else clean_text
                        caption_id = None
                        if not (city_caption or summary_card or country_question) and self._booking_in_progress():
                            script = booking_script[1] if booking_script and booking_script[0] == self.session.current_voice_turn_id else ""
                            prefix = caption.strip().casefold().rstrip(".!?।…")
                            if script and script.casefold().startswith(prefix) and len(script) > len(caption):
                                caption = script
                            elif (caption.strip() and muted_turn is None and len(caption.split()) <= 3
                                  and len(current_assistant_audio) > max(3, 2 * len(caption.split())) * 48000):
                                caption_id = uuid4().hex
                        shown_text = "" if summary_card else (caption or "...")

                        await self.send_json({
                            "type": "bot_spoken_text",
                            "text": shown_text or "...",
                            **({"replaceProvisional": True} if country_question else {}),
                            **({"captionId": caption_id} if caption_id else {}),
                            "tag": final_tag,
                            "turnId": self.session.current_voice_turn_id
                        })
                        
                        if user_text and user_text != "Hello":
                            self.session.add_transcript_turn("user", user_text)
                        if summary_card:
                            self.session.add_transcript_turn("model", summary_card)
                        elif caption and caption != "...":
                            self.session.add_transcript_turn("model", caption)
                        log_live_voice_conversation(user_text, summary_card or caption or "...", dict(self.session.booking_slots))
                        await self.send_json({
                            "type": "reply_complete",
                            "userText": user_text,
                            "botText": shown_text,
                            **({"captionId": caption_id} if caption_id else {}),
                            "tag": final_tag,
                            "totalChunks": self.session.chunk_index,
                            "slots": self.session.get_frontend_slots(),
                            "userName": self.session.user_name,
                            "userConcern": self.session.user_concern,
                            "userProfession": getattr(self.session, "user_profession", "") or "",
                            "userCity": self.session.booking_slots.get("city"),
                            "userCountry": self.session.booking_slots.get("country"),
                            "userCountryCode": self.session.booking_slots.get("country_code"),
                            "userPincode": self.session.booking_slots.get("pincode"),
                            "userDoctor": self.session.booking_slots.get("doctor_name"),
                            "userPhone": self.session.booking_slots.get("phone"),
                            **({"resumeSpeech": country_question} if country_question else {}),
                        })
                        
                        # Background Bot STT transcription only if we did not get native transcription and have audio
                        if caption_id and self.session.transcript_history and self.session.transcript_history[-1] == ("model", caption.strip()):
                            history = self.session.transcript_history
                            asyncio.create_task(self._repair_booking_caption(current_assistant_audio, self._voice_lang(),
                                                                             history[-1], len(history) - 1, caption_id))
                        elif not caption and not self.session.full_bot_reply and len(current_assistant_audio) > 0:
                            asyncio.create_task(self.transcribe_bot_audio(current_assistant_audio))
                            
                    else:
                        await self.send_json({"type": "idle"})
                    
                    # ⚡ RESET FOR NEXT VOICE TURN (Distinct chat bubble & clear transcription accumulator) ⚡
                    self.session.chunk_index = 0
                    self.session.display_str = ""
                    self.session.full_bot_reply = ""
                    self.session.current_user_transcription = ""
                    self.session.latest_typed_user_text = ""
                    self.session.current_voice_turn_id += 1
                    city_caption = None
                    booking_script = None
                    muted_turn = None
                    caption_audio_offset = 0
                    self.session.reset_activity_timer()
                    self.session.latest_client_history = []
                    self.session.clear_voice_intercept_flags()
                    await self.sync_slots_to_gemini()
                    if correction_note and not is_correction_reply:
                        await self.request_spoken_correction(correction_note)
        except Exception as e:
            import traceback
            print(f"[ERROR] Error parsing Gemini WS frame: {e}", flush=True)
            traceback.print_exc()

    async def stream_gemini_chat_reply(self, user_text, history, system_prompt):
        try:
            api_key = os.getenv("GEMINI_API_KEY_NEW") or os.getenv("GEMINI_API_KEY")
            contents = sanitize_gemini_history(history)
            safe_text = user_text or ""
            
            if contents and contents[-1]["role"] == "user":
                if safe_text:
                    contents[-1]["parts"][0]["text"] += " \n " + safe_text
            else:
                if safe_text:
                    contents.append({"role": "user", "parts": [{"text": safe_text}]})
            
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_TEXT_MODEL}:streamGenerateContent?alt=sse&key={api_key}"
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "generationConfig": {"temperature": 0.2}
            }
            
            display_str = ""
            best_tag = detect_best_tag(user_text, "")
            
            max_retries = 3
            success = False
            last_error = None
            
            for attempt in range(max_retries):
                try:
                    display_str = "" # Reset on retry
                    async with httpx.AsyncClient() as client:
                        async with client.stream("POST", url, json=payload, timeout=30.0) as response:
                            if response.status_code != 200:
                                raise Exception(f"Gemini REST failure: {response.status_code}")
                                
                            async for line in response.aiter_lines():
                                line = line.strip()
                                if not line.startswith("data: "):
                                    continue
                                payload_data = line[6:]
                                if not payload_data:
                                    continue
                                
                                try:
                                    json_data = json.loads(payload_data)
                                    parts = json_data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                                    for part in parts:
                                        delta = part.get("text", "")
                                        if delta and not part.get("thought"):
                                            display_str += delta
                                            await self.send_json({
                                                "type": "bot_text_chunk",
                                                "text": delta,
                                                "tag": best_tag
                                            })
                                except Exception:
                                    pass
                    success = True
                    break
                except Exception as e:
                    last_error = e
                    if "50" in str(e) or "429" in str(e): # Handle 5xx and 429
                        print(f"[WARNING] Gemini API error: {e}. Retrying {attempt+1}/{max_retries}...")
                        await asyncio.sleep(2 * (attempt + 1))
                    else:
                        raise e
            
            if not success:
                if last_error is not None:
                    raise last_error
                raise RuntimeError("Gemini REST request failed after maximum retries")
            
            final_text = clean_assistant_text(display_str.strip() or "Okay.")
            final_tag, new_pending = detect_best_tag_with_fallback(
                user_text, final_text, self.session.pending_action_tag
            )
            self.session.pending_action_tag = new_pending
            
            await self.send_json({
                "type": "bot_spoken_text",
                "text": final_text,
                "tag": final_tag
            })
                    
            await self.send_json({
                "type": "reply_complete",
                "userText": user_text or "Text Input",
                "botText": final_text,
                "tag": final_tag,
                "totalChunks": 0
            })
            self.session.reset_activity_timer()
        except Exception as e:
            print(f"[ERROR] Chat mode text generation error: {e}")
            fallback_text = "I'm sorry, I am having trouble processing that right now. Please try asking again."
            await self.send_json({
                "type": "bot_spoken_text",
                "text": fallback_text
            })
            await self.send_json({
                "type": "reply_complete",
                "userText": user_text or "Text Input",
                "botText": fallback_text,
                "tag": final_tag if 'final_tag' in locals() else None,
                "totalChunks": 0
            })
            self.session.reset_activity_timer()

    async def transcribe_interrupted_bot_text(self, audio_bytes, turn_id):
        try:
            lang = self.session.current_language or 'en-IN'
            bot_text = await transcribe_voice_data(audio_bytes, 24000, language_code=lang)
            if bot_text:
                clean_text = clean_assistant_text(bot_text).strip()
                if clean_text:
                    if not clean_text.endswith("..."):
                        clean_text += " ..."
                    best_tag = detect_best_tag(self.session.latest_typed_user_text, clean_text)
                    await self.send_json({
                        "type": "bot_spoken_text",
                        "text": clean_text,
                        "tag": best_tag,
                        "turnId": turn_id
                    })
        except Exception as e:
            print(f"Error transcribing interrupted bot text: {e}")
