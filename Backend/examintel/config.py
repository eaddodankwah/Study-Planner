"""Configuration for the ExamIntel Agents section.

Everything a deployment might want to change lives here: branding, the
forecast model version/weights, upload limits, and the educational taxonomy.
No API keys or provider secrets belong in this module — the AI Gateway owns
those. Keeping these values in one place means the interface and the analysis
engine cannot drift apart.
"""

BRAND = {
    "name": "EXAMINTEL",
    "tagline": "Evidence-led exam preparation",
    "section": "Agents",
    "model_version": "examintel-stat-1.0",
}

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_TEXT_CHARS = 140000
MAX_QUESTIONS = 120
MAX_TOPICS = 30

ALLOWED_EXTENSIONS = {
    "txt", "md", "csv", "json", "pdf", "docx", "pptx", "png", "jpg", "jpeg",
}

DOCUMENT_KINDS = {
    "lecture": "Lecture material",
    "past_exam": "Past examination",
    "syllabus": "Course outline / syllabus",
    "assignment": "Assignment / quiz",
    "marking_scheme": "Marking scheme / model answer",
    "other": "Other material",
}

# The scoring model is versioned and transparent. Weights are a starting
# statistical baseline, not learned parameters; they are deliberately exposed
# in the UI so a forecast can be read critically.
FORECAST_WEIGHTS = {
    "paper_recurrence": 0.30,
    "recency": 0.12,
    "lecture_coverage": 0.20,
    "objective_alignment": 0.15,
    "pattern_consistency": 0.13,
    "data_quality": 0.10,
}

PRIORITY_BANDS = [
    (0.72, "High"),
    (0.48, "Medium"),
    (0.0, "Consider"),
]

QUESTION_CATEGORIES = [
    "Define", "Explain", "Discuss", "Compare", "Contrast", "Evaluate",
    "Analyse", "Calculate", "Derive", "Demonstrate", "Design", "Implement",
    "Apply", "Critically assess",
]

CATEGORY_VERBS = {
    "Define": ("define", "state", "identify", "list", "what is"),
    "Explain": ("explain", "describe", "outline", "how", "why"),
    "Discuss": ("discuss", "examine", "consider"),
    "Compare": ("compare", "similarities"),
    "Contrast": ("contrast", "differences", "distinguish"),
    "Evaluate": ("evaluate", "judge", "assess the value"),
    "Analyse": ("analyse", "analyze", "break down"),
    "Calculate": ("calculate", "compute", "determine the value", "solve"),
    "Derive": ("derive", "show that", "prove"),
    "Demonstrate": ("demonstrate", "show how"),
    "Design": ("design", "construct", "propose"),
    "Implement": ("implement", "write code", "program"),
    "Apply": ("apply", "use the", "given that"),
    "Critically assess": ("critically", "critique", "to what extent"),
}

BLOOM_LEVELS = {
    "Define": "Remember",
    "Explain": "Understand",
    "Discuss": "Understand",
    "Compare": "Analyse",
    "Contrast": "Analyse",
    "Analyse": "Analyse",
    "Evaluate": "Evaluate",
    "Critically assess": "Evaluate",
    "Apply": "Apply",
    "Calculate": "Apply",
    "Derive": "Apply",
    "Demonstrate": "Apply",
    "Design": "Create",
    "Implement": "Create",
}

STOPWORDS = {
    "about", "above", "after", "again", "against", "also", "among", "answer",
    "area", "based", "because", "been", "before", "being", "below", "between",
    "both", "brief", "chapter", "clear", "course", "describe", "detail",
    "details", "discuss", "each", "either", "every", "exam", "example",
    "explain", "express", "following", "from", "given", "have", "here",
    "how", "into", "its", "itself", "just", "lecture", "level", "like",
    "list", "make", "many", "marks", "more", "most", "must", "need", "none",
    "note", "notes", "number", "only", "other", "others", "our", "out",
    "over", "part", "question", "questions", "rather", "same", "section",
    "should", "show", "slide", "slides", "some", "such", "than", "that",
    "their", "them", "then", "there", "these", "they", "this", "those",
    "through", "topic", "topics", "under", "unit", "until", "use", "using",
    "very", "week", "were", "what", "when", "where", "which", "while",
    "with", "within", "without", "would", "your",
}

LIMITATIONS = [
    "Forecasts are evidence-led study guidance, not knowledge of a future paper.",
    "No confidential or upcoming examination content is used or implied.",
    "Scores are uncalibrated model scores, not probabilities of appearance.",
    "Extracted questions and topics may be imperfect; review and correct them.",
    "The statistical baseline is not a trained predictive model.",
]
