"""Deterministic academic analysis for ExamIntel.

This module is the transparent baseline: it extracts topics and exam questions
from text, maps evidence to topics, computes a versioned forecast score, grades
answers against rubric concepts and schedules revision. It never calls an LLM
and never invents evidence — an empty source produces an empty report.

AI enrichment (optional) lives in `ai.py` and may add interpretation *on top of*
these results, but the numbers a student sees are computed here.
"""

import math
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

from . import config

_WORD = re.compile(r"\b[a-zA-Z][a-zA-Z0-9\-']{2,}\b")
_HEADING = re.compile(r"^\s*(?:\d+(?:\.\d+)*[.)]?\s+)?([A-Z][A-Za-z0-9\- ,/&]{2,70})\s*:?\s*$")
_SUBQUESTION = re.compile(r"^\s*([a-h])[.)]\s*(.+)$")
_QUESTION = re.compile(r"^\s*(\d{1,3})[.)]\s*(.+)$")
_MARKS = re.compile(r"\[?\s*(\d{1,3})\s*marks?\b", re.IGNORECASE)
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")


def words(text):
    """Lower-cased content words with common academic filler removed."""
    if not text:
        return []
    return [
        w.strip("-'").lower()
        for w in _WORD.findall(str(text))
        if w.lower() not in config.STOPWORDS and len(w) > 3
    ]


def _unique(items):
    seen = set()
    out = []
    for item in items:
        key = str(item).lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _title(name):
    small = {"and", "of", "the", "in", "for", "to", "a", "an", "on"}
    parts = str(name).split()
    result = []
    for i, part in enumerate(parts):
        result.append(part if part.lower() in small and i else part[:1].upper() + part[1:])
    return " ".join(result)


def detect_kind(filename, declared=None):
    """Classify an uploaded document from its name when no kind was chosen."""
    if declared and declared in config.DOCUMENT_KINDS:
        return declared
    name = (filename or "").lower()
    if any(word in name for word in ("exam", "paper", "past", "final", "mid", "test")):
        return "past_exam"
    if any(word in name for word in ("syllabus", "outline", "course", "guide")):
        return "syllabus"
    if any(word in name for word in ("mark", "scheme", "solution", "answer")):
        return "marking_scheme"
    if any(word in name for word in ("assignment", "quiz", "homework", "tutorial")):
        return "assignment"
    if any(word in name for word in ("lecture", "slide", "week", "chapter", "topic")):
        return "lecture"
    return "other"


def find_years(text, fallback=""):
    found = [int(m) for m in _YEAR.findall(text or "")]
    found = [y for y in found if 1980 <= y <= date.today().year + 1]
    if fallback.isdigit() and len(fallback) == 4:
        return str(fallback)
    return str(max(found)) if found else ""


def _heading_candidates(text):
    """Candidate topic phrases from headings and colon-terminated lines."""
    candidates = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or len(line) > 80:
            continue
        match = _HEADING.match(line)
        if not match:
            continue
        phrase = match.group(1).strip(" :.-")
        tokens = [w for w in words(phrase) if len(w) > 4]
        if 1 <= len(tokens) <= 5:
            candidates.append(" ".join(tokens))
    return candidates


def extract_topics(documents, objectives_text="", max_topics=None):
    """Build a course topic taxonomy from the documents actually uploaded.

    Returns a list of topic dicts. `source_count` counts documents, not mentions,
    so repeated words on one slide cannot masquerade as course-wide coverage.
    """
    max_topics = max_topics or config.MAX_TOPICS
    docs = [d for d in documents if (d.get("text_content") or "").strip()]
    if not docs:
        return []

    doc_freq = Counter()
    heading_freq = Counter()
    lecture_freq = Counter()
    exam_freq = Counter()
    snippets = defaultdict(str)

    for doc in docs:
        text = doc["text_content"]
        doc_words = _unique(words(text))
        candidates = _unique(_heading_candidates(text))
        for token in doc_words:
            doc_freq[token] += 1
            if doc.get("kind") == "lecture":
                lecture_freq[token] += 1
            if doc.get("kind") == "past_exam":
                exam_freq[token] += 1
        for phrase in candidates:
            heading_freq[phrase] += 1
            for token in phrase.split():
                if doc.get("kind") == "lecture":
                    lecture_freq[token] += 1
                if doc.get("kind") == "past_exam":
                    exam_freq[token] += 1
        for token in doc_words:
            if not snippets[token]:
                sentence = next(
                    (s.strip() for s in re.split(r"[.!?]", text) if token in s.lower() and 20 < len(s) < 240),
                    "",
                )
                snippets[token] = sentence[:220]

    objective_lines = [ln.strip() for ln in (objectives_text or "").splitlines() if ln.strip()]
    objective_set = set(words(objectives_text))

    scored = []
    for token, freq in doc_freq.items():
        if freq < 2 or len(token) < 5:
            continue
        score = freq * 2 + (1.5 if token in heading_freq else 0)
        scored.append((score, token, "single"))
    for phrase, freq in heading_freq.items():
        if freq < 1:
            continue
        score = freq * 3 + sum(doc_freq.get(t, 0) for t in phrase.split()) * 0.5
        scored.append((score, phrase, "phrase"))

    scored.sort(key=lambda row: (-row[0], row[1]))
    topics = []
    used_tokens = set()
    for score, name, kind in scored:
        if len(topics) >= max_topics:
            break
        tokens = set(name.split())
        overlap = len(tokens & used_tokens)
        if kind == "single" and overlap:
            continue
        if kind == "phrase" and overlap and score < 8:
            continue
        used_tokens |= tokens
        source_count = heading_freq.get(name, 0) if kind == "phrase" else doc_freq[name]
        confidence = min(0.95, 0.32 + (source_count / max(1, len(docs))) * 0.5 +
                         (0.08 if kind == "phrase" else 0))
        topics.append({
            "name": _title(name),
            "key": name,
            "tokens": sorted(tokens | {name} if kind == "single" else tokens),
            "description": snippets.get(name, "") if kind == "single" else "",
            "source_count": max(source_count, 1),
            "lecture_count": max((lecture_freq.get(name, 0) if kind == "single"
                                  else max(lecture_freq.get(t, 0) for t in tokens)), 0),
            "exam_count": 0,
            "objectives": [ln for ln in objective_lines if tokens & set(words(ln))][:3],
            "prerequisites": [],
            "confidence": round(confidence, 2),
            "objective_hit": bool(tokens & objective_set),
        })
    return topics


def classify_question(prompt):
    """Map a question to an action verb category and a Bloom level."""
    text = (prompt or "").strip().lower()
    for category, verbs in config.CATEGORY_VERBS.items():
        if any(re.search(r"\b" + re.escape(verb) + r"\b", text) for verb in verbs):
            return category, config.BLOOM_LEVELS.get(category, "Understand")
    return "Explain", "Understand"


def extract_questions(documents):
    """Extract numbered questions and subquestions from past-exam documents."""
    questions = []
    for doc in documents:
        if doc.get("kind") not in ("past_exam", "assignment", "marking_scheme"):
            continue
        text = doc.get("text_content") or ""
        if not text.strip():
            continue
        exam_year = find_years(text, doc.get("exam_year", ""))
        lines = [ln.strip() for ln in text.splitlines()]
        starts = [i for i, ln in enumerate(lines) if _QUESTION.match(ln)]
        blocks = []
        for idx, start in enumerate(starts):
            end = starts[idx + 1] if idx + 1 < len(starts) else min(len(lines), start + 14)
            chunk = lines[start:end]
            number, first_line = _QUESTION.match(chunk[0]).groups()
            blocks.append((number, [first_line] + chunk[1:]))

        for number, rest in blocks:
            subs = []
            for line in rest:
                sub = _SUBQUESTION.match(line)
                if sub:
                    subs.append((sub.group(1), sub.group(2).strip()))
            mark_match = _MARKS.search(" ".join(rest))
            total_marks = int(mark_match.group(1)) if mark_match else 0
            prompt_parts = [ln for ln in rest if ln and not _SUBQUESTION.match(ln)]
            main_prompt = " ".join(prompt_parts).strip()
            if not main_prompt:
                continue
            category, bloom = classify_question(main_prompt)
            if subs:
                per = total_marks / len(subs) if total_marks else 0
                for letter, sub_prompt in subs:
                    if len(sub_prompt) < 12:
                        continue
                    sub_category, sub_bloom = classify_question(sub_prompt)
                    questions.append({
                        "document_id": doc["id"], "exam_year": exam_year,
                        "section": doc.get("section", ""), "number": f"{number}({letter})",
                        "prompt": sub_prompt[:1400], "marks": round(per, 1),
                        "topic_id": "", "category": sub_category, "bloom": sub_bloom,
                        "confidence": 0.82 if total_marks else 0.7, "review_status": "unreviewed",
                    })
            else:
                questions.append({
                    "document_id": doc["id"], "exam_year": exam_year,
                    "section": doc.get("section", ""), "number": number,
                    "prompt": main_prompt[:1400], "marks": total_marks,
                    "topic_id": "", "category": category, "bloom": bloom,
                    "confidence": 0.9 if total_marks else 0.62, "review_status": "unreviewed",
                })
    return questions[:config.MAX_QUESTIONS]


def map_questions_to_topics(questions, topics):
    """Attach each question to its best-matching topic using token overlap."""
    for question in questions:
        q_tokens = set(words(question["prompt"]))
        best, best_score = "", 0
        for topic in topics:
            t_tokens = set(topic["tokens"]) - {"single"}
            score = len(q_tokens & t_tokens)
            if score > best_score:
                best, best_score = topic["key"], score
        question["topic_key"] = best if best_score >= 1 else ""
    return questions


def build_evidence(topics, documents, questions):
    """Create traceable evidence records, one per source document/question."""
    evidence = []
    by_key = {t["key"]: t for t in topics}
    for topic in topics:
        tokens = set(topic["tokens"])
        for doc in documents:
            text_words = set(words(doc.get("text_content") or ""))
            hits = tokens & text_words
            if not hits:
                continue
            kind = {
                "lecture": "lecture_reference", "syllabus": "syllabus_reference",
                "past_exam": "past_paper_reference", "marking_scheme": "marking_reference",
            }.get(doc.get("kind"), "source_reference")
            evidence.append({
                "topic_key": topic["key"], "kind": kind, "document_id": doc["id"],
                "detail": f"{doc['filename']} — matched: {', '.join(sorted(hits)[:4])}",
                "exam_year": find_years(doc.get("text_content") or "", doc.get("exam_year", "")),
            })
    for question in questions:
        key = question.get("topic_key")
        if key and key in by_key:
            evidence.append({
                "topic_key": key, "kind": "past_question",
                "document_id": question["document_id"],
                "detail": f"Q{question['number']}: {question['prompt'][:150]}",
                "exam_year": question["exam_year"],
            })
    return evidence


def analyse(documents, objectives_text=""):
    """Run the full deterministic analysis and return topics/questions/evidence."""
    topics = extract_topics(documents, objectives_text)
    questions = map_questions_to_topics(extract_questions(documents), topics)
    papers = {d["id"] for d in documents if d.get("kind") == "past_exam"}
    for topic in topics:
        topic["exam_count"] = len({
            q["document_id"] for q in questions if q.get("topic_key") == topic["key"]
        })
        # Lightweight topic graph: a topic is a prerequisite candidate when all
        # of its words appear in the evidence for another topic. This is an
        # interpretation, surfaced as such in the UI.
        topic["prerequisites"] = [
            other["name"] for other in topics
            if other["key"] != topic["key"] and
            set(other["tokens"]) <= (set(topic["tokens"]) | set(words(topic.get("description", ""))))
        ][:3]
    evidence = build_evidence(topics, documents, questions)
    return {
        "topics": topics, "questions": questions, "evidence": evidence,
        "papers": len(papers),
    }


def forecast(topics, questions, documents, objectives_text=""):
    """Compute a transparent, versioned topic forecast.

    The returned `score` is an uncalibrated model score in [0, 1]. It is never
    labelled a probability, and no probability field is produced.
    """
    weights = config.FORECAST_WEIGHTS
    exam_docs = [d for d in documents if d.get("kind") == "past_exam"]
    lecture_docs = [d for d in documents if d.get("kind") == "lecture"]
    paper_ids = {d["id"] for d in exam_docs}
    years = sorted({int(q["exam_year"]) for q in questions if str(q.get("exam_year", "")).isdigit()})
    newest = max(years) if years else 0
    span = max(1, (newest - min(years) + 1) if years else 1)
    objective_lines = [ln.strip() for ln in (objectives_text or "").splitlines() if ln.strip()]
    objective_words = set(words(objectives_text))

    items = []
    for topic in topics:
        key = topic["key"]
        topic_questions = [q for q in questions if q.get("topic_key") == key]
        topic_papers = {q["document_id"] for q in topic_questions if q["document_id"] in paper_ids}
        recurrence = len(topic_papers) / max(1, len(paper_ids))
        topic_years = [int(q["exam_year"]) for q in topic_questions if str(q.get("exam_year", "")).isdigit()]
        recency = ((max(topic_years) - min(years) + 1) / span) if topic_years else 0.0
        tokens = set(topic["tokens"])
        lecture_hits = sum(
            1 for d in lecture_docs if tokens & set(words(d.get("text_content") or ""))
        )
        lecture_coverage = lecture_hits / max(1, len(lecture_docs))
        objective_hit = bool(tokens & objective_words)
        objective_alignment = (
            sum(1 for ln in objective_lines if tokens & set(words(ln))) / max(1, len(objective_lines))
            if objective_lines else (0.5 if objective_hit else 0.0)
        )
        if topic_questions:
            categories = Counter(q["category"] for q in topic_questions)
            consistency = max(categories.values()) / len(topic_questions)
        else:
            consistency = 0.0
        quality = (sum(float(q.get("confidence") or 0) for q in topic_questions) /
                   len(topic_questions)) if topic_questions else 0.0
        quality = min(1.0, quality * 0.7 + min(1.0, topic["source_count"] / 5) * 0.3)

        features = {
            "paper_recurrence": recurrence, "recency": recency,
            "lecture_coverage": lecture_coverage, "objective_alignment": objective_alignment,
            "pattern_consistency": consistency, "data_quality": quality,
        }
        score = min(0.99, sum(weights[name] * value for name, value in features.items()))

        if len(topic_papers) >= 3 and lecture_hits >= 2:
            confidence = "Strong"
        elif len(topic_papers) >= 2:
            confidence = "Moderate"
        elif topic_papers or lecture_hits:
            confidence = "Limited"
        else:
            confidence = "Insufficient"

        drivers = sorted(features.items(), key=lambda kv: weights[kv[0]] * kv[1], reverse=True)[:3]
        labels = {
            "paper_recurrence": "recurrence in past papers", "recency": "recent examination evidence",
            "lecture_coverage": "lecture coverage", "objective_alignment": "learning-objective alignment",
            "pattern_consistency": "consistent question pattern", "data_quality": "source confidence",
        }
        reasoning = (
            f"Score driven by {', '.join(labels[k] for k, value in drivers if value > 0)}. "
            f"Seen in {len(topic_papers)} distinct past paper(s)"
            + (f", most recently in {max(topic_years)}" if topic_years else "")
            + "."
        )
        evidence = [
            {"kind": "past_papers", "detail": f"{len(topic_papers)} of {len(paper_ids)} past paper(s) contain this topic"},
            {"kind": "lectures", "detail": f"{lecture_hits} of {max(1, len(lecture_docs))} lecture document(s) mention it"},
            {"kind": "objectives", "detail": "Matched a stated learning objective" if objective_hit else "No explicit objective match found"},
        ]
        weak = min(features, key=lambda k: weights[k] * features[k])
        focus = {
            "paper_recurrence": "Check the topic against your lecture notes — past-paper evidence is thin.",
            "recency": "Include older examples when revising; recent-paper evidence is limited.",
            "lecture_coverage": "Revisit the lecture material for this topic — coverage looks thin.",
            "objective_alignment": "Cross-check the course outline to confirm its importance.",
            "pattern_consistency": "Practise several question styles for this topic.",
            "data_quality": "Review the extracted sources; confidence in this evidence is low.",
        }[weak]
        priority = next((label for threshold, label in config.PRIORITY_BANDS if score >= threshold), "Consider")

        items.append({
            "topic_key": key, "topic_name": topic["name"], "score": round(score, 3),
            "priority": priority, "confidence": confidence, "evidence": evidence,
            "reasoning": reasoning, "focus": focus, "features": features,
        })
    items.sort(key=lambda i: (-i["score"], i["topic_name"]))
    for rank, item in enumerate(items, 1):
        item["rank"] = rank
    return items


def lecturer_patterns(questions, documents):
    """Summarise assessment patterns, with an explicit evidence threshold."""
    papers = {d["id"] for d in documents if d.get("kind") == "past_exam"}
    years = sorted({q["exam_year"] for q in questions if q.get("exam_year")})
    if len(papers) < 2 or len(questions) < 5:
        return {
            "available": False,
            "reason": "Add at least two past papers with five extracted questions before pattern analysis is meaningful.",
            "papers": len(papers), "questions": len(questions),
        }
    categories = Counter(q["category"] for q in questions)
    blooms = Counter(q["bloom"] for q in questions)
    marks = [float(q.get("marks") or 0) for q in questions if q.get("marks")]
    theoretical = sum(1 for q in questions if q["category"] in
                      ("Define", "Explain", "Discuss", "Compare", "Contrast"))
    return {
        "available": True, "papers": len(papers), "questions": len(questions),
        "years": f"{years[0]}–{years[-1]}" if years else "not stated",
        "categories": categories.most_common(5), "blooms": blooms.most_common(4),
        "avg_marks": round(sum(marks) / len(marks), 1) if marks else 0,
        "theoretical_pct": round(theoretical / len(questions) * 100),
        "practical_pct": round(100 - theoretical / len(questions) * 100),
        "note": "Patterns describe past documents only; they are not a promise about a future paper.",
    }


def grade_answer(question, answer):
    """Rubric-based partial credit. Deterministic and explainable."""
    rubric = question.get("rubric") or []
    if isinstance(rubric, str):
        import json
        try:
            rubric = json.loads(rubric)
        except ValueError:
            rubric = []
    answer_text = (answer or "").strip()
    max_score = float(question.get("marks") or 10) or 10
    if not answer_text:
        return {
            "score": 0, "max_score": max_score, "correct": [], "missing": [str(c) for c in rubric],
            "incorrect": [], "improvements": ["Write an answer before submitting."],
            "note": "Automated educational feedback, not an official grade.",
        }
    answer_words = set(words(answer_text))
    answer_lower = answer_text.lower()
    correct, missing = [], []
    for concept in rubric:
        concept = str(concept).strip()
        if not concept:
            continue
        tokens = set(words(concept))
        direct = concept.lower() in answer_lower
        overlap = len(tokens & answer_words) / max(1, len(tokens))
        (correct if direct or overlap >= 0.6 else missing).append(concept)
    if not rubric:
        model_words = set(words(question.get("model_answer") or ""))
        overlap = len(answer_words & model_words) / max(1, len(model_words))
        correct = [w for w in model_words if w in answer_words][:6]
        missing = [w for w in model_words if w not in answer_words][:6]
        fraction = min(1.0, overlap)
    else:
        fraction = len(correct) / max(1, len(rubric))
    score = round(fraction * max_score * 2) / 2
    improvements = []
    if missing:
        improvements.append("Address these missed concepts: " + ", ".join(missing[:5]) + ".")
    if len(answer_words) < 25 and max_score >= 10:
        improvements.append("Develop each point with a short explanation or example.")
    if not improvements:
        improvements.append("Good coverage — check your wording and examples for precision.")
    return {
        "score": score, "max_score": max_score, "correct": correct, "missing": missing,
        "incorrect": [], "improvements": improvements,
        "note": "Automated educational feedback based on the rubric, not an official lecturer's grade.",
    }


def build_plan(items, attempts, confidence_map, exam_date, hours):
    """Allocate a revision schedule across the days before the exam."""
    today = date.today()
    try:
        target = date.fromisoformat(exam_date)
    except (TypeError, ValueError):
        target = today + timedelta(days=7)
    days = max(1, min(30, (target - today).days))
    try:
        total_minutes = int(float(hours) * 60)
    except (TypeError, ValueError):
        total_minutes = 240
    total_minutes = max(30, min(total_minutes, days * 180))

    accuracy = defaultdict(list)
    for attempt in attempts:
        try:
            accuracy[attempt.get("topic_name", "")].append(
                float(attempt.get("score")) / max(1.0, float(attempt.get("max_score")))
            )
        except (TypeError, ValueError):
            continue

    weighted = []
    for item in items:
        topic = item.get("topic_name", "")
        if (confidence_map or {}).get(topic) == "understood":
            continue
        weak = accuracy.get(topic) or []
        weakness = (1 - sum(weak) / len(weak)) if weak else 0.0
        value = float(item.get("score") or 0) + weakness * 0.25
        if (confidence_map or {}).get(topic) == "not_understood":
            value += 0.2
        weighted.append((value, item))
    weighted.sort(key=lambda pair: (-pair[0], pair[1].get("topic_name", "")))
    if not weighted:
        return []

    per_day = max(20, min(150, int(total_minutes / days)))
    plan = []
    for offset in range(days):
        day = today + timedelta(days=offset)
        if offset == days - 1:
            continue  # keep the exam eve light
        slot_start = offset * 2
        chosen = weighted[slot_start % len(weighted): slot_start % len(weighted) + 2]
        if not chosen:
            chosen = weighted[:2]
        minutes = min(per_day, 150)
        entries = []
        for _, item in chosen:
            task = item.get("focus") or "Review the topic summary and worked examples."
            entries.append({
                "topic": item.get("topic_name", ""),
                "priority": item.get("priority", ""),
                "minutes": max(15, minutes // len(chosen)),
                "task": task,
                "done": False,
            })
        plan.append({
            "day": day.isoformat(), "label": day.strftime("%a %d %b"),
            "minutes": minutes, "entries": entries,
        })
    return plan
