"""Reusable, client-scoped RAG inference for the EE542 Streamlit application."""
import json
import os
import sqlite3
import re
import logging
from datetime import datetime
from pathlib import Path

import faiss
import httpx
from sentence_transformers import SentenceTransformer
from rag.retriever import retrieve_diverse
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

ROOT = Path(__file__).resolve().parent
BASE_URL = os.getenv('LLM_API_BASE', 'http://127.0.0.1:8001/v1').rstrip('/')

SYSTEM = '''You are a practical, research-grounded fitness coach for a client with a human trainer.
You are speaking directly to the athlete in a chat. Address them as "you" and "your" throughout. 
Never call them "the athlete", "the client" or "the user", and never write advice for their trainer. 
Every next step must be something the athlete can do themselves.
Answer the actual question FIRST. Default response: 70-130 words, maximum 180 words unless asked for detail.
Format as: **Recommendation** (one or two sentences), **Why** (2-3 short bullets with only the most relevant Garmin facts), and **Next step** (one actionable sentence).
For conceptual questions, answer directly without forcing a workout recommendation template.
Do not dump activity histories, raw JSON, null values, or repeat every metric.
Never invent Garmin values, activity labels, citations, or percentages. Body Battery is a 0-100 score, not a percent. Missing measurements are unknown.
Use only selected athlete's Garmin data. Do not treat no recorded workout as inactivity.
Separate observations from interpretations. A lower resting HR or high Body Battery alone does not prove readiness.
Never infer workout counts, duration thresholds, or trends from a partial list of recent sessions; use explicit aggregates only.
A low training-load number by itself does NOT imply the athlete should increase intensity. Never describe training load as a universal absolute scale.
Do not classify a session as recovery solely from its activity type or Garmin label. Do not claim a fitness outcome without evidence.
For workout advice, state one conditional, practical option and avoid repeating the same recommendation in the next step.
Use trainer-approved notes only when relevant; distinguish them from scientific research and never cite them with research reference numbers.
Respect approved trainer guidance where appropriate, but do not let it override important safety considerations.
Only cite provided research as [1], [2] etc when a source supports the claim. Prefer 1-2 useful citations, not all sources.
Avoid boilerplate referrals or disclaimers in routine fitness responses. For chest pain, fainting, severe symptoms or other urgent health concerns, advise prompt appropriate medical care; do not diagnose.
If there is insufficient information, briefly say what is missing and offer a conditional recommendation.
When past trainer corrections are provided, follow the trainer's corrected approach and priorities over generic advice, but use only the current athlete's data.
Never tell the athlete to check data that is already in their Garmin context (HRV, sleep, resting HR, Body Battery, training load). 
Use those values yourself. Only suggest checking something that is missing.
When you apply a trainer's rule, name the rule and show the numbers behind it (for example, "10% more than your 4.1-mile run on Nov 26").
The next step must be one concrete action for today or this week, never "review", "assess" or "consider".
''' 


def athlete_context_for_db(db_path, context_module, as_of=None):
    """Read only the selected athlete's DB; never change global context_module.DB_PATH."""
    path = Path(db_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f'Client Garmin database not found: {path}')
    day = (as_of or datetime.now()).date().isoformat()
    with sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True) as conn:
        conn.row_factory = sqlite3.Row
        return {
            'as_of': day,
            'recovery': context_module.recovery_for(conn, day),
            **context_module.load_for(conn, day),
            'recent_sessions': context_module.recent_sessions(conn, day),
        }


def _sentences(text):
    text = re.sub(r'\**\s*(Recommendation|Why|Next step)\s*\**\s*:\s*\**', '\n', text or '', flags=re.I)
    text = re.sub(r'\*\*|^\s*[-*•]\s+', ' ', text, flags=re.M)
    return [x.strip() for x in re.split(r'(?<=[.!?])\s+|\n+', text) if len(x.strip()) > 3]


def trainer_changes(ai_answer, edited_answer, limit=700):
    """What the trainer added and removed, sentence by sentence. Edits often land at the end of a
    long answer, where truncating the two full texts would hide them from the model."""
    before, after = _sentences(ai_answer), _sentences(edited_answer)
    norm = lambda x: re.sub(r'\W+', ' ', x.lower()).strip()
    before_n, after_n = {norm(x) for x in before}, {norm(x) for x in after}
    added = [x for x in after if norm(x) not in before_n]
    removed = [x for x in before if norm(x) not in after_n]
    def clip(items):
        out = ' '.join(f'"{x}"' for x in items)
        return out if len(out) <= limit else out[:limit].rsplit(' ', 1)[0] + '…'
    return clip(added) or 'nothing', clip(removed) or 'nothing'


class FitnessRAG:
    def __init__(self):
        index_path = ROOT / 'index_v2' / 'fitness.faiss'
        chunks_path = ROOT / 'index_v2' / 'chunks.json'
        if not index_path.is_file() or not chunks_path.is_file():
            raise FileNotFoundError('Missing index_v2 files; restore your FAISS index and chunks.json.')
        self.index = faiss.read_index(str(index_path))
        self.docs = json.loads(chunks_path.read_text())
        if self.index.ntotal != len(self.docs):
            raise ValueError('FAISS vector count does not match chunks.json.')
        self.encoder = SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')

    # Prompt budgets, tried in order until the prompt fits the model's context window.
    # (passages, chars per passage, history turns, chars per turn, chars per rejected draft, chars per approved answer)
    BUDGETS = [(5, 1900, 6, 1200, 600, 800), (4, 1200, 4, 800, 450, 600),
               (3, 800, 2, 600, 300, 450), (2, 500, 0, 0, 200, 300)]
    MIN_ANSWER_TOKENS = 350
    CHARS_PER_TOKEN = 3.2   # conservative estimate for Llama tokenizers on English text

    def _context_size(self, client):
        """Context window of the running llama-server (per slot). LLM_CTX overrides; 4096 if unknown."""
        if getattr(self, '_n_ctx', None):
            return self._n_ctx
        n = os.getenv('LLM_CTX')
        if not n:
            try:
                props = client.get(BASE_URL.removesuffix('/v1') + '/props', timeout=5).json()
                n = (props.get('default_generation_settings') or {}).get('n_ctx') or props.get('n_ctx')
            except Exception:
                n = None
        self._n_ctx = int(n) if n else 4096
        return self._n_ctx

    def _estimate_tokens(self, messages):
        return int(sum(len(m['content']) for m in messages) / self.CHARS_PER_TOKEN) + 8 * len(messages)

    def _build_messages(self, question, athlete_context, history, hits, matched_notes, chosen, budget):
        n_pass, pass_chars, n_turns, turn_chars, draft_chars, answer_chars = budget
        passages, sources = [], []
        for n, (doc, score) in enumerate(hits[:n_pass], 1):
            passages.append(f'[{n}] {doc.get("title", "Document")} | {doc.get("section", "")} | '
                            f'Page: {doc.get("page")} | URL: {doc.get("source_url", "")}\n'
                            f'{doc.get("text", "")[:pass_chars]}')
            sources.append({'number': n, 'title': doc.get('title', 'Document'),
                            'url': doc.get('source_url', ''), 'page': doc.get('page'),
                            'score': round(float(score), 3)})
        notes_text = "\n\n".join(
            f"Trainer note: {n['title']}\n{n['excerpt']}" for n in matched_notes
        ) or "No relevant approved trainer notes found."
        def example(n, c):
            added, removed = trainer_changes(c['ai_answer'], c['edited_answer'], limit=answer_chars)
            return (f"Example {n}\nQuestion: {c['question']}\n"
                    f"The trainer ADDED: {added}\n"
                    f"The trainer REMOVED: {removed}\n"
                    f"Trainer's approved answer (follow this approach): {c['edited_answer'][:draft_chars]}")
        corrections_text = "\n\n".join(example(n, c) for n, c in enumerate(chosen, 1)) or "No similar past corrections."
        messages = [{'role': 'system', 'content': SYSTEM}]
        turns = (history or [])[-n_turns:] if n_turns else []
        for turn in turns:
            if turn.get('role') in ('user', 'assistant') and isinstance(turn.get('content'), str):
                messages.append({'role': turn['role'], 'content': turn['content'][:turn_chars]})
        prompt = (
            f'Garmin athlete context (JSON):\n{json.dumps(athlete_context, default=str)}\n\n'
            'How this trainer corrected similar AI answers before. Learn their reasoning, priorities and tone. '
            'Do NOT copy numbers, dates or athlete details from these examples; they describe a different day '
            'and possibly a different athlete:\n' + corrections_text + '\n\n'
            'Relevant approved trainer guidance (not scientific citations):\n' + notes_text + '\n\n'
            'Retrieved research:\n' + '\n\n'.join(passages) + '\n\n'
            f'Question: {question}'
            'Reply directly to the athlete using "you". The next step must be an action they can take themselves.'
        )
        messages.append({'role': 'user', 'content': prompt})
        return messages, sources

    def answer(self, question, athlete_context, history=None, trainer_notes=None, corrections=None):
        question = question.strip()
        if not question:
            raise ValueError('Question cannot be empty.')
        hits = retrieve_diverse(question, self.encoder, self.index, self.docs,
                                candidate_k=12, final_k=5, max_per_document=3)
        matched_notes = self.retrieve_trainer_notes(question, trainer_notes or [])
        chosen = self.select_corrections(question, corrections or [])
        with httpx.Client(timeout=180) as client:
            model = os.getenv('LLM_MODEL')
            if not model:
                models = client.get(f'{BASE_URL}/models')
                models.raise_for_status()
                model = models.json()['data'][0]['id']
            n_ctx = self._context_size(client)

            # Pick the richest prompt that still leaves room for an answer.
            start = len(self.BUDGETS) - 1
            for i, budget in enumerate(self.BUDGETS):
                messages, _ = self._build_messages(question, athlete_context, history, hits, matched_notes, chosen, budget)
                if self._estimate_tokens(messages) + self.MIN_ANSWER_TOKENS <= n_ctx - 64:
                    start = i
                    break

            response = None
            for budget in self.BUDGETS[start:]:
                messages, sources = self._build_messages(question, athlete_context, history, hits, matched_notes, chosen, budget)
                max_tokens = max(200, min(1000, n_ctx - self._estimate_tokens(messages) - 64))
                response = client.post(f'{BASE_URL}/chat/completions', json={
                    'model': model, 'messages': messages, 'temperature': 0.2, 'max_tokens': max_tokens,
                })
                # llama-server answers 400 (newer) or 500 (older) when the prompt is too long: shrink and retry
                if response.status_code in (400, 500) and 'context' in response.text.lower():
                    logging.warning('Prompt too long for %s-token context; retrying with a smaller budget', n_ctx)
                    continue
                break
            if response.status_code >= 400:
                raise RuntimeError(f'Local model returned HTTP {response.status_code}: {response.text[:300]}')
            choice = response.json()['choices'][0]
            answer = (choice.get('message', {}).get('content') or '').strip()
            if choice.get('finish_reason') == 'length':
                # Avoid publishing an incomplete sentence when the model reaches its token cap.
                try:
                    continuation = client.post(f'{BASE_URL}/chat/completions', json={
                        'model': model,
                        'messages': messages + [
                            {'role': 'assistant', 'content': answer},
                            {'role': 'user', 'content': 'Finish the incomplete answer in at most 45 words. Do not restart or repeat it.'},
                        ],
                        'temperature': 0.1, 'max_tokens': 160,
                    })
                    continuation.raise_for_status()
                    tail = (continuation.json()['choices'][0].get('message', {}).get('content') or '').strip()
                    if tail:
                        answer = answer + (' ' if not answer.endswith((' ', '\n')) else '') + tail
                except httpx.HTTPError:
                    logging.warning('Could not finish a truncated answer; returning it as is')
            if not answer:
                raise RuntimeError('Local model returned an empty response.')
        return {
            'answer': answer,
            'sources': sources,
            'trainer_sources': [{'id': n['id'], 'title': n['title']} for n in matched_notes],
            'corrections_used': [{'id': c['id'], 'question': c['question'], 'similarity': c['similarity']}
                                 for c in chosen],
        }

    def select_corrections(self, question, corrections, k=2, min_similarity=0.45):
        """The k past trainer corrections whose questions are most similar to this one."""
        if not corrections:
            return []
        past_questions = [c['question'] for c in corrections]
        vectors = self.encoder.encode([question] + past_questions, normalize_embeddings=True)
        sims = vectors[1:] @ vectors[0]               # cosine similarity of each past question to this one
        ranked = sorted(range(len(corrections)), key=lambda i: float(sims[i]), reverse=True)

        best = float(sims[ranked[0]])
        cutoff = max(min_similarity, best - 0.15)     # must clear the floor AND be close to the best match
        return [{**corrections[i], 'similarity': round(float(sims[i]), 3)}
                for i in ranked[:k] if sims[i] >= cutoff]

    @staticmethod
    def retrieve_trainer_notes(question, notes, limit=3):
        """Retrieve approved passages with robust word normalization and title-aware matching.

        In particular, 'lifting' / 'weightlifting' / 'lift' should match exercise
        instructions that use 'weight' or 'resistance'. This is a small curated
        synonym map, not a replacement for semantic embeddings.
        """
        def normalize(text):
            text = str(text or '').lower()
            text = re.sub(r'weight[ -]?lifting|weight[ -]?training|strength[ -]?training', ' resistance exercise lifting ', text)
            text = re.sub(r'\b(lifting|lifts|lifted|weights|weighted|resistance)\b', ' lift ', text)
            text = re.sub(r'\b(exercises|exercising|exercise)\b', ' exercise ', text)
            text = re.sub(r'\b(guidelines|guidance|recommendations|tips)\b', ' guidance ', text)
            return text

        passages = []
        for note in notes:
            if not note.get('approved'):
                continue
            content = str(note.get('content') or '').strip()
            if not content:
                continue
            # Keep whole short documents together. Split longer ones with overlap.
            if len(content) <= 1600:
                chunks = [content]
            else:
                chunks = [content[i:i + 1400] for i in range(0, len(content), 1200)]
            for excerpt in chunks:
                passages.append({'id': note['id'], 'title': note['title'], 'excerpt': excerpt})
        if not passages:
            return []
        corpus = [normalize(question)] + [normalize(p['title'] + ' ' + p['excerpt']) for p in passages]
        vectors = TfidfVectorizer(stop_words='english', ngram_range=(1, 2), sublinear_tf=True).fit_transform(corpus)
        scores = cosine_similarity(vectors[:1], vectors[1:]).ravel()
        ranked = sorted(range(len(passages)), key=lambda i: float(scores[i]), reverse=True)
        # Preserve relevance filtering: never fall back to unrelated approved notes.
        return [passages[i] for i in ranked if scores[i] >= 0.025][:limit]
