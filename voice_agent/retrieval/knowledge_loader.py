import os
from pathlib import Path

# Module-level cache for the compiled knowledge base
_cached_knowledge = None

def get_compiled_knowledge(force_reload=False):
    global _cached_knowledge
    if _cached_knowledge is not None and not force_reload:
        return _cached_knowledge

    # ⚡ Check Redis cache first (instant sub-millisecond fetch)
    if not force_reload:
        try:
            from voice_agent.services.redis_service import get_cached_knowledge_from_redis
            redis_data = get_cached_knowledge_from_redis()
            if redis_data:
                _cached_knowledge = redis_data
                print(f"[INFO] [REDIS] Knowledge Base fetched directly from Redis! Length: {len(_cached_knowledge)} chars.")
                return _cached_knowledge
        except Exception as e:
            pass

    try:
        base_dir = Path(__file__).resolve().parent.parent

        knowledge_dir = os.path.join(base_dir, 'knowledge')
        
        if not os.path.exists(knowledge_dir):
            # Fallback if the folder is missing
            return "Ultimate Smile Design is a premium dental network connecting patients with Authorised Smile Designers for Veneers and Crowns."
            
        combined_parts = []
        # List all yaml files in sorted order to ensure deterministic structure
        yaml_files = sorted([f for f in os.listdir(knowledge_dir) if f.endswith('.yaml')])
        
        for yaml_file in yaml_files:
            file_path = os.path.join(knowledge_dir, yaml_file)
            try:
                with open(file_path, 'r', encoding='utf-8') as f:
                    content = f.read().strip()
                    if content:
                        combined_parts.append(content)
            except Exception as e:
                print(f"Error reading knowledge file {yaml_file}: {e}")
                
        if combined_parts:
            _cached_knowledge = "\n\n".join(combined_parts)
            print(f"[INFO] Knowledge Base loaded from YAML files! Length: {len(_cached_knowledge)} chars.")
        else:
            _cached_knowledge = "Ultimate Smile Design is a premium dental network connecting patients with Authorised Smile Designers for Veneers and Crowns."
            
    except Exception as e:
        print(f"[ERROR] Failed to load Knowledge Base: {e}")
        _cached_knowledge = "Ultimate Smile Design is a premium dental network connecting patients with Authorised Smile Designers for Veneers and Crowns."
        
    return _cached_knowledge


# ---------------------------------------------------------------------------
# Topic lookup for Gemini Live: the Live system instruction carries only an index
# of the knowledge topics; the model fetches the full topic text with the
# lookup_knowledge tool. Redis per-topic keys first, local YAML files as fallback.
# ---------------------------------------------------------------------------
_KNOWLEDGE_DIR = os.path.join(Path(__file__).resolve().parent.parent, 'knowledge')
_cached_index = None
_cached_compact = None

# Gemini Live knowledge mode. Default (0): a small topic index in the prompt plus the lookup_knowledge tool, which
# returns only the 1-2 matching intents (a few hundred tokens) from RAM - the old lookup returned whole topics
# (up to ~4K tokens) and was slow. The ~17K-token inline copy was re-billed on every model call (~Rs 27 on a
# 5-minute booking call). GEMINI_LIVE_INLINE_KNOWLEDGE=1 puts the compact Knowledge Base back in the prompt.
LIVE_INLINE_KNOWLEDGE = os.getenv("GEMINI_LIVE_INLINE_KNOWLEDGE", "0").strip().lower() not in ("0", "false", "no")


def _compact_topic(text, keep_questions=2):
    """A topic's YAML without the parts only a search needs: keywords, emotion tags, comment and separator
    lines, and all but the first few sample questions. voice_response / follow_up / rules stay word-for-word."""
    out, skip, in_questions, questions = [], False, False, 0
    for line in text.split('\n'):
        stripped = line.strip()
        # An unindented line without ':' continues the current key ('emotion:' then 'emotional' on its own line)
        if line and not line.startswith((' ', '\t', '-')) and ':' in line:
            key = line.split(':', 1)[0].strip()
            skip = key in ('keywords', 'emotion')
            in_questions = key in ('user_questions', 'user_scenarios')
            questions = 0
            if skip:
                continue
        elif skip:
            continue
        if stripped.startswith('#') or (stripped and set(stripped) <= set('-=')):
            continue
        if in_questions and line.startswith('- '):
            questions += 1
            if questions > keep_questions:
                continue
        if stripped:
            out.append(line.rstrip())
    return '\n'.join(out)


def get_compact_knowledge(force_reload=False):
    """The whole Knowledge Base, compacted, for the Gemini Live system prompt (see LIVE_INLINE_KNOWLEDGE)."""
    global _cached_compact
    if _cached_compact is not None and not force_reload:
        return _cached_compact
    parts = []
    for topic in list_knowledge_topics():
        text = get_knowledge_topic(topic)
        if text:
            parts.append(f"### {topic}\n" + _compact_topic(text))
    _cached_compact = "\n\n".join(parts)
    return _cached_compact


def list_knowledge_topics():
    try:
        return sorted(f[:-5] for f in os.listdir(_KNOWLEDGE_DIR) if f.endswith('.yaml'))
    except Exception:
        return []


def get_knowledge_topic(topic):
    """Full text of one knowledge topic (e.g. 'treatments'), or None if unknown/unavailable."""
    name = str(topic or "").strip().lower().replace(".yaml", "")
    if name not in list_knowledge_topics():
        return None
    # Kept in RAM after the first read: a lookup during a call never waits on Redis or the disk
    if name in _topic_text_cache:
        return _topic_text_cache[name]
    text = None
    try:
        from voice_agent.services.redis_service import lookup_knowledge_topic_from_redis
        text = lookup_knowledge_topic_from_redis(name)
    except Exception:
        pass
    if not text:
        try:
            with open(os.path.join(_KNOWLEDGE_DIR, name + '.yaml'), 'r', encoding='utf-8') as f:
                text = f.read().strip() or None
        except Exception as e:
            print(f"[ERROR] Failed to read knowledge topic {name}: {e}")
            return None
    if text:
        _topic_text_cache[name] = text
    return text


_topic_text_cache = {}


def preload_knowledge():
    """Read every topic into RAM (and build the intent search index) before the first call needs it."""
    _intent_entries()
    return len(_topic_text_cache)


def _topic_intents(text, sample_questions=3):
    """[(intent, [first questions])] parsed from a topic's YAML text."""
    intents, cur, in_q = [], None, False
    for line in text.split('\n'):
        if line.startswith('intent:'):
            cur = (line.split(':', 1)[1].strip(), [])
            intents.append(cur)
            in_q = False
        elif cur and line.startswith('user_questions:'):
            in_q = True
        elif in_q and line.startswith('- '):
            if len(cur[1]) < sample_questions:
                cur[1].append(line[2:].strip())
        elif line.strip() and not line.startswith(' '):
            in_q = False
    return intents


def get_knowledge_index(force_reload=False):
    """Compact topic -> intents index used in the Gemini Live system instruction."""
    global _cached_index
    if _cached_index is not None and not force_reload:
        return _cached_index
    lines = []
    for topic in list_knowledge_topics():
        text = get_knowledge_topic(topic) or ""
        parts = []
        for intent, qs in _topic_intents(text):
            parts.append(f"{intent} ({'; '.join(qs)})" if qs else intent)
        lines.append(f"- {topic}: " + ", ".join(parts))
    _cached_index = "\n".join(lines)
    return _cached_index


def _intent_blocks(text):
    """{intent_name: block_text} for each 'intent:' block in a topic's YAML text.
    A top-level 'id:' line sitting just before an intent belongs to that intent."""
    blocks, cur_name, cur_lines = {}, None, []
    for line in text.split('\n'):
        if line.startswith('intent:'):
            carried = []
            while cur_lines and not cur_lines[-1].strip():
                cur_lines.pop()
            if cur_lines and cur_lines[-1].startswith('id:'):
                carried = [cur_lines.pop()]
            if cur_name:
                blocks[cur_name] = '\n'.join(cur_lines).strip()
            cur_name, cur_lines = line.split(':', 1)[1].strip().lower(), carried + [line]
        else:
            cur_lines.append(line)
    if cur_name:
        blocks[cur_name] = '\n'.join(cur_lines).strip()
    return blocks


def _normalize_intent(name):
    return str(name or "").strip().lower().replace(' ', '_')


# ---------------------------------------------------------------------------
# Small, fast lookup: only the matching intents go back to Gemini (word-for-word voice_response / follow_up /
# rules, without the search-only parts), so the reply after the tool call starts quickly.
# ---------------------------------------------------------------------------
_STOP_WORDS = {
    "a", "an", "the", "is", "are", "am", "was", "were", "be", "do", "does", "did", "i", "me", "my", "you", "your",
    "we", "our", "us", "it", "its", "this", "that", "these", "those", "of", "to", "in", "on", "for", "with", "and",
    "or", "can", "could", "would", "will", "should", "what", "which", "who", "how", "why", "when", "where", "there",
    "have", "has", "had", "about", "tell", "please", "get", "if", "so", "not", "any", "some", "from", "at", "by",
    "as", "into", "more", "know", "want", "like", "just", "also", "very", "really", "patient", "they", "them",
}
_PROFESSION_INTENT = "profession_smile_connection"
_cached_entries = None


def _words(text):
    import re
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").casefold()) if w not in _STOP_WORDS and len(w) > 1}


def _intent_entries():
    """[(topic, intent, block, questions, keyword_phrases)] for every intent, built once from the RAM copies."""
    global _cached_entries
    if _cached_entries is not None:
        return _cached_entries
    entries = []
    for topic in list_knowledge_topics():
        text = get_knowledge_topic(topic) or ""
        for name, block in _intent_blocks(text).items():
            questions, keywords, section = [], [], None
            for line in block.split('\n'):
                if line and not line.startswith((' ', '\t', '-')) and ':' in line:
                    section = line.split(':', 1)[0].strip()
                elif line.startswith('- ') and section in ('user_questions', 'user_scenarios'):
                    questions.append(line[2:].strip().strip('"'))
                elif line.startswith('- ') and section == 'keywords':
                    keywords.append(line[2:].strip().strip('"').casefold())
            entries.append((topic, name, block, questions, keywords))
    _cached_entries = entries
    return entries


def _search_intents(question, limit=2):
    """Best intents for the patient's question by word overlap with each intent's sample questions, keywords
    and name. The runner-up is only added when it scores close to the best match."""
    q_words = _words(question)
    q_text = " " + " ".join(str(question or "").casefold().split()) + " "
    if not q_words:
        return []
    scored = []
    for entry in _intent_entries():
        _topic, name, _block, questions, keywords = entry
        best = 0.0
        for uq in questions:
            uq_words = _words(uq)
            if uq_words:
                best = max(best, len(q_words & uq_words) / len(q_words | uq_words))
        best += 0.25 * sum(1 for k in keywords if f" {k} " in q_text)
        best += 0.2 * len(q_words & _words(name.replace('_', ' ')))
        if best > 0:
            scored.append((best, entry))
    scored.sort(key=lambda item: -item[0])
    if not scored or scored[0][0] < 0.2:
        return []
    top = scored[0][0]
    return [entry for score, entry in scored[:limit] if score >= 0.75 * top]


def _profession_block(block, question):
    """The profession intent without the other ~29 professions: its rules plus the patient's profession
    (or, when it is not listed, one 'Profession: analogy' line each, to pick the closest)."""
    head, professions, current, tail_started = [], {}, None, False
    for line in block.split('\n'):
        if tail_started:
            continue
        if line.startswith('professions:'):
            current = ''
            continue
        if current is None:
            head.append(line)
        elif line and not line.startswith(' '):
            tail_started = True  # keywords: after the professions
        elif line.startswith('  ') and not line.startswith('   ') and line.strip().endswith(':'):
            current = line.strip()[:-1]
            professions[current] = [line]
        elif current:
            professions[current].append(line)
    q_words = _words(question)
    matched = [lines for key, lines in professions.items()
               if q_words & _words(key.replace('_', ' ')) or q_words & _words(
                   next((l.split(':', 1)[1] for l in lines if l.strip().startswith('profession:')), ''))]
    if not matched:
        listing = []
        for key, lines in professions.items():
            prof = next((l.split(':', 1)[1].strip() for l in lines if l.strip().startswith('profession:')), key)
            analogy = next((l.split(':', 1)[1].strip().strip('"') for l in lines if l.strip().startswith('analogy:')), '')
            listing.append(f"  - {prof}: {analogy}")
        body = ["professions (closest one's analogy; ask lookup_knowledge again with that profession for its full "
                "voice_response if needed):"] + listing
    else:
        body = ["professions:"] + [l for lines in matched[:2] for l in lines]
    return '\n'.join(head + body)


def _answer_block(name, block, question):
    if name == _PROFESSION_INTENT:
        block = _profession_block(block, question)
    text = _compact_topic(block, keep_questions=0)
    return '\n'.join(l for l in text.split('\n') if l.strip() not in ('user_questions:', 'user_scenarios:'))


def lookup_knowledge(topics=None, intents=None, question=None):
    """lookup_knowledge tool handler: only the intents the answer needs, never a whole topic when avoidable.
    1. the intent names the model picked from the index (searched in every topic: the topic it names can be off),
    2. otherwise the best 1-2 intents for the patient's question,
    3. otherwise the named topics, compacted. voice_response / follow_up / rules always stay word-for-word."""
    if isinstance(topics, str):
        topics = [topics]
    if isinstance(intents, str):
        intents = [intents]
    wanted = [_normalize_intent(i) for i in (intents or []) if _normalize_intent(i)][:3]
    picked = [e for e in _intent_entries() if e[1] in wanted]
    if not picked and question:
        picked = _search_intents(question)
    if picked:
        found = {}
        for topic, name, block, _q, _k in picked:
            text = _answer_block(name, block, question or " ".join(wanted))
            found[topic] = f"{found[topic]}\n\n{text}" if topic in found else text
        return {"status": "ok", "knowledge": found}
    found, missing = {}, []
    for t in topics or []:
        text = get_knowledge_topic(t)
        if text:
            found[str(t).strip().lower()] = _compact_topic(text)
        else:
            missing.append(t)
    if not found:
        return {"status": "unavailable", "missing": missing, "available_topics": list_knowledge_topics(),
                "message": "Answer only from facts already in your instructions; never invent details."}
    return {"status": "ok", "knowledge": found, **({"missing": missing} if missing else {})}
