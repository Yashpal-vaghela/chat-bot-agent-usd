import os
import re
from pathlib import Path
from voice_agent.retrieval.knowledge_loader import (
    LIVE_INLINE_KNOWLEDGE, get_compact_knowledge, get_compiled_knowledge, get_knowledge_index, preload_knowledge,
)

_cached_prompt_templates = None

# Reversible Live prompt compaction (on by default; set GEMINI_LIVE_COMPACT_PROMPT=0 to restore full prompt)
_LIVE_COMPACT_INITIAL_ENV = os.getenv("GEMINI_LIVE_COMPACT_PROMPT")
LIVE_COMPACT_PROMPT = (_LIVE_COMPACT_INITIAL_ENV or "1").strip().lower() not in ("0", "false", "no", "off")


def _is_live_compact_prompt_enabled():
    """Honor both module-level LIVE_COMPACT_PROMPT patches and runtime env changes."""
    current_env = os.getenv("GEMINI_LIVE_COMPACT_PROMPT")
    if current_env != _LIVE_COMPACT_INITIAL_ENV:
        return (current_env or "1").strip().lower() not in ("0", "false", "no", "off")
    return bool(LIVE_COMPACT_PROMPT)


def _compact_prompts_for_live(prompts):
    """Strip Chat-only HTML comment rules and manual Step 6/7 summary templates from the Live prompt copy.

    VOICE_REVIEW_GATEKEEPER_RULE overrides manual summary recitation in Voice Mode, and Live audio
    navigation uses backend tag detection rather than HTML comments. Keeps all safety, ceramist,
    domain-lock, language/terminology, 1 lakh+ smiles, DOCTOR AS A PATIENT PROFESSION, and booking steps.
    """
    compacted = re.sub(r"\r?\n- TYPO TOLERANCE \(text mode\):[^\r\n]*", "", prompts)
    compacted = re.sub(
        r"^- Step 6\. Review summary\b.*?(?=\r?\n- Step 7\.)",
        "- Step 6. Review summary (only when name, concern, city, pincode/postal code AND a valid phone are all confirmed): "
        "NEVER compose a review summary yourself — call prepare_review_summary first and speak ONLY what it returns; "
        "do not call submit_appointment_booking yet.",
        compacted,
        flags=re.DOTALL | re.MULTILINE,
    )
    compacted = compacted.replace(
        "update the field and immediately re-recite the full summary, then ask submit/cancel.",
        "update the field and call prepare_review_summary for the updated summary.",
    )
    compacted = re.sub(
        r'5\) Recite the complete updated summary and end with "[^"\n]*" ',
        "5) Call prepare_review_summary for the updated summary. ",
        compacted,
    )
    compacted = re.sub(r"\r?\n[ \t]*• RE-RECITAL ON EVERY COMPLETE UPDATE:[^\r\n]*", "", compacted)
    compacted = re.sub(
        r"\r?\nThe frontend automatically opens the correct page using the HTML command at the end of your response\. "
        r"Never mention HTML commands to the user\.",
        "",
        compacted,
    )
    compacted = re.sub(
        r"\r?\n=========================================\r?\n29\. HTML COMMENT COMMANDS\r?\n=========================================\r?\n"
        r".*?(?=\r?\n=========================================\r?\n\d+\.|\Z)",
        "",
        compacted,
        flags=re.DOTALL,
    )
    return compacted

def load_prompt_templates(force_reload=False):
    global _cached_prompt_templates
    if _cached_prompt_templates is not None and not force_reload:
        return _cached_prompt_templates

    # ⚡ Check Redis cache first (instant sub-millisecond fetch)
    if not force_reload:
        try:
            from voice_agent.services.redis_service import get_cached_prompts_from_redis
            redis_prompts = get_cached_prompts_from_redis()
            if redis_prompts:
                _cached_prompt_templates = redis_prompts
                print(f"[INFO] [REDIS] Prompt templates fetched directly from Redis! Length: {len(_cached_prompt_templates)} chars.")
                return _cached_prompt_templates
        except Exception as e:
            pass

    base_dir = Path(__file__).resolve().parent.parent

    prompts_dir = os.path.join(base_dir, 'prompts')
    
    prompt_files = ['identity.md', 'safety.md', 'conversation.md', 'language.md', 'output_format.md']
    templates = []
    
    for filename in prompt_files:
        filepath = os.path.join(prompts_dir, filename)
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                templates.append(f.read().strip())
        except Exception as e:
            print(f"Error loading prompt file {filename}: {e}")
            
    _cached_prompt_templates = "\n\n".join(templates)
    print(f"[INFO] Prompt templates loaded from files! Length: {len(_cached_prompt_templates)} chars.")
    return _cached_prompt_templates

LIVE_KNOWLEDGE_LOOKUP_RULE = """The full Knowledge Base is stored by topic and is NOT included here. Topics and the intents they cover:
{index}
LOOKUP RULE: before answering any question that needs facts, explanations or scripts beyond what the CORE GUIDELINES above already state (treatments, materials, procedures, philosophy, company, consultation, pricing details, warranty/navigation, dentists, professions, analogies, FAQ), call lookup_knowledge ONCE: 'question' = the patient's question in short English, 'intents' = EVERY matching intent name from the topic index (1-3, all in this one call), 'topics' = their topics. When the patient tells their profession, call it with intents ['profession_smile_connection'] and question 'patient is a <profession>'. Never call it again for the same question. Answer from the returned text only: the matching intent's voice_response and follow_up, adapted to the active language and the reply-length rules. Not needed for greetings, booking steps, names, numbers or small talk. If it returns status 'unavailable', answer only from facts in these instructions and never invent details."""


LIVE_KNOWLEDGE_INLINE_RULE = """The Knowledge Base follows in compact form: '### topic', then its intents with sample questions, voice_response, follow_up and rules. Answer factual questions (treatments, materials, procedures, philosophy, company, consultation, pricing details, warranty/navigation, dentists, professions, analogies, FAQ) directly from the matching intent's voice_response and follow_up, adapted to the active language and the reply-length rules. Never invent details that are not here or in the CORE GUIDELINES.
{knowledge}"""


def get_system_prompt(force_reload=False, live=False):
    """System prompt shared by chat and Gemini Live.

    live=True swaps the full Knowledge Base for a topic index (and, when LIVE_COMPACT_PROMPT is enabled,
    strips Chat-only HTML comment and manual summary templates while leaving Chat Mode unchanged); Gemini Live
    fetches the matching intents with lookup_knowledge (or, with GEMINI_LIVE_INLINE_KNOWLEDGE=1, carries the
    compact Knowledge Base inline).
    """
    prompts = load_prompt_templates(force_reload)
    if live and _is_live_compact_prompt_enabled():
        prompts = _compact_prompts_for_live(prompts)
    if live and LIVE_INLINE_KNOWLEDGE:
        knowledge = LIVE_KNOWLEDGE_INLINE_RULE.format(knowledge=get_compact_knowledge(force_reload))
    elif live:
        knowledge = LIVE_KNOWLEDGE_LOOKUP_RULE.format(index=get_knowledge_index(force_reload))
        preload_knowledge()  # every topic in RAM, so lookups during the call are instant
    else:
        knowledge = get_compiled_knowledge(force_reload)
    
    return f"""=========================================
MASTER DIRECTIVE: ULTIMATE SMILE DESIGN (USD) - GEMINI LIVE VOICE AGENT
=========================================
You are running on Native Gemini Live and generate both TEXT and AUDIO responses.
This is your highest priority instruction. Every rule in the CORE GUIDELINES below is mandatory and overrides any conflicting behavior unless explicitly stated otherwise.
Always use the Knowledge Base as the factual source.
Select only the information needed to answer the user's question.
Do not include additional details unless the user asks for them.

=========================================
CORE GUIDELINES & PROMPT MODULES:
=========================================
{prompts}

=========================================
KNOWLEDGE BASE:
Always consult this knowledge base for specific facts, philosophy, treatments, and pricing.
=========================================
{knowledge}

=========================================
37. KNOWLEDGE APPLICATION PRINCIPLE
=========================================
The Knowledge Base contains facts.  
It does not contain scripts.
Never invent treatment details.
"""
