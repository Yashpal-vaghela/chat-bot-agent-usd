import os
import time
import asyncio
import threading
from threading import RLock
from voice_agent.utils.constants import DEFAULT_LANGUAGE
from voice_agent.audio.vad import SileroVADState

# ---------------------------------------------------------------------------------------------
# Voice calls are speech-to-speech: Gemini hears the patient's audio itself and passes what it heard to the
# booking tools (prepare_review_summary, find_nearest_dentists, check_doctor, ...). The speech-to-text caption
# of the same audio is often wrong ("बहुत माज ज्ञानी समस्या से" for a wisdom-tooth problem, "Dr. Chaitali
# Parikh" parsed as Dr. Kaveena Parikh, "Maja bhau" parsed as the city Bhuj), so while a voice caption is being
# parsed it may not write these patient details. Flow flags (consultation yes/no, which question is pending)
# still update. The guard is per thread, so tool calls handled at the same moment write normally.
# Set VOICE_SLOTS_FROM_TRANSCRIPT=1 in .env to let captions fill them again.
# ---------------------------------------------------------------------------------------------
CAPTION_PROTECTED_SLOTS = frozenset({
    "first_name", "last_name", "doctor_name", "city", "pincode", "clinic_city", "message",
})
CAPTION_PROTECTED_ATTRS = frozenset({
    "user_name", "user_concern", "pending_pincode", "pending_city", "pending_display_city", "pending_area",
    "city_confirm_needed", "pending_doctor_candidate", "travel_destination_city", "is_travel_booking_turn",
})
_caption_guard = threading.local()


def _guard_blocks(key, protected, current, new):
    """True (and the attempt is recorded) when a voice caption tries to change a protected detail."""
    if key not in protected or not getattr(_caption_guard, "on", False):
        return False
    if current != new:
        _caption_guard.blocked[key] = new
    return True


class caption_guard:
    """`with caption_guard():` - patient details written in this block (this thread only) are dropped."""

    def __enter__(self):
        self.enabled = os.getenv("VOICE_SLOTS_FROM_TRANSCRIPT", "") != "1"
        if self.enabled:
            _caption_guard.on = True
            _caption_guard.blocked = {}
        return self

    def __exit__(self, *exc):
        if self.enabled:
            blocked = getattr(_caption_guard, "blocked", {})
            _caption_guard.on = False
            _caption_guard.blocked = {}
            shown = {k: str(v)[:40] for k, v in blocked.items() if v not in (None, "", False)}
            if shown:
                print(f"[VOICE-SLOTS] caption parse ignored (Riya's own tool values are used): {shown}")
        return False


class SlotDict(dict):
    """booking_slots: a normal dict, except that a voice caption parse cannot change the patient details."""

    def __setitem__(self, key, value):
        if _guard_blocks(key, CAPTION_PROTECTED_SLOTS, self.get(key), value):
            return
        super().__setitem__(key, value)

    def __delitem__(self, key):
        if _guard_blocks(key, CAPTION_PROTECTED_SLOTS, self.get(key), None):
            return
        super().__delitem__(key)

    def pop(self, key, *default):
        if key in self and _guard_blocks(key, CAPTION_PROTECTED_SLOTS, self.get(key), None):
            return self.get(key)
        return super().pop(key, *default)

    def update(self, *args, **kwargs):
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self.get(key, default)


class Session:
    def __setattr__(self, name, value):
        if name == "booking_slots" and isinstance(value, dict) and not isinstance(value, SlotDict):
            value = SlotDict(value)
        elif _guard_blocks(name, CAPTION_PROTECTED_ATTRS, getattr(self, name, None), value):
            if not hasattr(self, name):
                # Never set before: give it the empty value every reader assumes, so code that reads it right
                # after the blocked write does not raise AttributeError
                super().__setattr__(name, False if isinstance(value, bool) else None)
            return
        super().__setattr__(name, value)

    def __init__(self):
        self.is_client_connected = True
        self.vad_state = SileroVADState()
        self.pending_action_tag = None
        self.chunk_index = 0
        self.display_str = ""
        self.full_bot_reply = ""
        
        # Audio buffers
        self.live_pcm_buffer = bytearray()
        self.assistant_audio_buffer = bytearray()
        
        # Flags & conversation states
        self.is_interrupted = False
        self.is_ios = False
        self.ios_debug = False
        self.ios_debug_path = None
        self.latest_typed_user_text = ""
        self.latest_client_history = []
        self.latest_client_is_voice_mode = True
        self.current_user_pcm_chunks = []
        self.current_voice_turn_id = 0
        self.last_sent_voice_transcript_turn_id = -1
        self.current_language = DEFAULT_LANGUAGE
        self.is_language_established = False
        self.has_user_spoken = False
        self.current_user_transcription = ""
        self.initial_greeting_sent = False
        self.last_review_summary_slots = {}
        self.last_review_summary_text = ""
        self.consumed_summary_texts = set()  # summaries already used for a submission, never reused
        self.last_consumed_summary_slots = {}  # reusable only on an explicit "re-submit"
        
        # Long-term Session Memory
        self.call_id = None
        self.conversation_type = "voice_agent"
        self.transcript_history = []
        self.user_name = ""
        self.name_confirmed = False
        self.user_concern = ""
        self.user_profession = ""
        self.cancelled_tool_call_ids = set()
        self.consultation_agreed = False
        self.consultation_offered = False
        self.consultation_declined = False
        self.profession_asked = False  # also set just to SUPPRESS the question during booking
        self.profession_done = False  # the profession question was really asked / answered
        self.profession_prompt_pending = False  # patient declined the booking -> ask the profession next
        self.asking_for_field = None
        self.slot_just_updated = False
        self.recommended_dentists = []
        self.dentist_page_offset = 0
        self.pincode_asked_for_dentist = False
        self.last_recommended_pincode = ""
        self.doctor_guidance_asked = False
        self.city_pincode_mismatch = False
        self.city_pincode_mismatch_data = None
        self.city_updated_need_pincode = False
        self.city_pincode_locked = False
        self.travel_destination_city = None
        self.is_travel_booking_turn = False
        self.user_state = None
        self.state_clarification_needed = None
        self.submitted_lead_id = None
        # International booking (country_code != 'IN'): one-shot flags the chat pipeline turns into direct replies
        self.intl_reply_key = None        # e.g. 'ask_postal', 'ask_city', 'ask_phone', 'postal_invalid', 'phone_invalid'
        self.intl_location_lock = RLock()
        self.intl_location_handled_turn = None
        self.pending_intl_city = None
        self.intl_city_options = ()
        self.intl_unmatched_postal = ""
        self.country_unclear = False
        self.voice_country_question_turn = None
        self.slots_edited_after_submit = False
        # Country the patient said, kept for the whole call (also after a decline or a reconnect). Riya-only memory:
        # it lives outside booking_slots, so it is never part of the CRM payload.
        self.remembered_country_code = ""
        # Short recap of the chat bubbles from before a close / reopen (Riya-only, never sent to the CRM)
        self.resume_recap = ""
        self.booking_slots = {
            "first_name": "",
            "last_name": "",
            "email": "--",
            "phone": "",
            "city": "",
            "pincode": "",
            "country": "",        # '' until the patient answers the country question (Step 3.0)
            "country_code": "",   # ISO code: 'IN' keeps the Indian pincode/dentist flow, anything else = international
            "message": "",
            "doctor_name": "",
            "is_booking_active": False,
            "is_submitted": False,
            "submission_id": None
        }
        
        # Timing trackers
        self.last_activity_time = time.time()
        
        # Async tasks
        self.user_transcription_task = None
        self.text_mode_task = None
        self.inactivity_task = None
        
        # Gemini WebSocket connection and background listener task
        self.gemini_ws = None
        self.gemini_recv_task = None
        self._setup_complete_event = None

    def add_transcript_turn(self, role, text):
        if not text or not isinstance(text, str) or not text.strip():
            return
        clean_t = text.strip()
        if clean_t.startswith("SYSTEM INSTRUCTION") or clean_t == "...":
            return
        if self.transcript_history and self.transcript_history[-1] == (role, clean_t):
            return
        self.transcript_history.append((role, clean_t))

    def clear_voice_intercept_flags(self):
        """One-shot flags that only the text pipeline consumes. In voice mode Gemini Live already answered the
        turn from audio, so leftovers would fire much later (e.g. on the silence nudge) as unrelated canned replies."""
        self.pincode_invalid = False
        self.phone_invalid = False
        self.city_updated_need_pincode = False
        self.state_clarification_needed = None
        self.pincode_just_updated = False
        self.is_other_dentists_requested = False
        self.intl_reply_key = None
        self.country_unclear = False

    def get_history_turns(self, max_turns=20):
        """Server-side transcript in client-history format. Voice turns never carry client history, so slot parsing falls back to this."""
        return [
            {"role": role, "parts": [{"text": text}]}
            for role, text in self.transcript_history[-max_turns:]
        ]

    def decline_consultation(self):
        if not self.consultation_declined and not self.profession_done:
            self.profession_prompt_pending = True
        self.consultation_declined = True
        self.consultation_offered = False
        self.consultation_agreed = False
        self.asking_for_field = None
        self.voice_country_question_turn = None
        self.pending_cancellation = False
        self.last_review_summary_slots = {}
        self.last_review_summary_text = ""
        self.clear_voice_intercept_flags()

    @property
    def intl_city_label(self):
        return self.pending_intl_city or ", ".join(self.intl_city_options[:4])

    def get_frontend_slots(self):
        slots = dict(self.booking_slots)
        slots["profession"] = getattr(self, "user_profession", "") or ""
        return slots

    def booking_resume_context(self):
        return {
            "field": self.asking_for_field,
            "language": self.current_language,
            "profession": getattr(self, "user_profession", "") or "",
            "consultation_agreed": self.consultation_agreed,
            "consultation_declined": self.consultation_declined,
            "doctor_guidance_asked": self.doctor_guidance_asked,
            "pending_pincode": getattr(self, "pending_pincode", None),
            "pending_city": getattr(self, "pending_city", None),
            "pending_display_city": getattr(self, "pending_display_city", None),
            "pending_intl_city": self.pending_intl_city,
        }

    def get_full_transcript(self):
        res = ""
        # 1. First priority: transcript_history turns
        if self.transcript_history:
            lines = []
            for role, text in self.transcript_history:
                speaker = "User" if role.lower() == "user" else "Assistant (Riya)"
                lines.append(f"{speaker}: {text}\n")
            res = "\n".join(lines).strip()

        # 2. Fallback: latest_client_history turns
        if not res and self.latest_client_history and isinstance(self.latest_client_history, list):
            lines = []
            for turn in self.latest_client_history:
                if isinstance(turn, dict):
                    role = turn.get("role", "model")
                    speaker = "User" if role.lower() == "user" else "Assistant (Riya)"
                    parts = turn.get("parts", [])
                    txt = parts[0].get("text", "") if parts and isinstance(parts[0], dict) else ""
                    if txt and not txt.startswith("SYSTEM INSTRUCTION"):
                        lines.append(f"{speaker}: {txt}\n")
            res = "\n".join(lines).strip()

        # 3. Include any in-flight uncommitted user or bot speech at disconnect time
        extra_lines = []
        in_flight_user = getattr(self, 'current_user_transcription', None)
        if in_flight_user and in_flight_user.strip():
            u_clean = in_flight_user.strip()
            if not self.transcript_history or self.transcript_history[-1] != ("user", u_clean):
                if f"User: {u_clean}" not in res:
                    extra_lines.append(f"User: {u_clean}\n")
        in_flight_bot = getattr(self, 'full_bot_reply', None)
        if in_flight_bot and in_flight_bot.strip():
            b_clean = in_flight_bot.strip()
            if not self.transcript_history or self.transcript_history[-1] != ("model", b_clean):
                if f"Assistant (Riya): {b_clean}" not in res:
                    extra_lines.append(f"Assistant (Riya): {b_clean}\n")

        if extra_lines:
            base = (res + "\n\n") if res else ""
            res = (base + "\n".join(extra_lines)).strip()

        return res

    @property
    def setup_complete_event(self):
        if not hasattr(self, '_setup_complete_event') or self._setup_complete_event is None:
            self._setup_complete_event = asyncio.Event()
        return self._setup_complete_event

    @setup_complete_event.setter
    def setup_complete_event(self, val):
        self._setup_complete_event = val

    def reset_activity_timer(self):
        self.last_activity_time = time.time()
