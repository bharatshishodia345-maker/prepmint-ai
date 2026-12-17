import logging
import os

from django.conf import settings
from google import genai
from google.genai import types

from quiz.models import BankQuestion, Question

logger = logging.getLogger(__name__)

GEMINI_MODEL = "gemini-3.5-flash-lite"
VALID_TUTOR_MODES = {"explain", "trick", "concept"}


class TutorServiceError(Exception):
    """Raised when the AI Study Tutor fails to generate a response."""


def _build_tutor_prompt(
    *,
    question: Question | BankQuestion,
    user_identity: str,
    mode: str,
    user_query: str = "",
) -> str:
    mode_instructions = {
        "explain": (
            "Explain clearly why the correct option is right and briefly why the other options "
            "are incorrect. Include a 1-line memory trick at the end."
        ),
        "trick": (
            "Give a punchy, memorable short trick / mnemonic / elimination shortcut so the "
            "student can solve this type of question in under 10 seconds."
        ),
        "concept": (
            "Provide a crisp, structured mini-lesson on the underlying concept behind this "
            "question with key definitions and exam-relevant takeaways."
        ),
    }

    options_block = "\n".join(
        f"- **{key}**: {val}" for key, val in question.options.items()
    )

    prompt = (
        f"You are an encouraging, expert AI Study Tutor helping student `{user_identity}`.\n"
        "Respond in crisp, friendly Hinglish/English using clean structured Markdown "
        "(bullet points, **bold key terms**, and a short memory trick where helpful).\n\n"
        f"**Task ({mode.upper()}):** {mode_instructions[mode]}\n\n"
        f"**Question:** {question.question_text}\n"
        f"**Options:**\n{options_block}\n"
        f"**Correct Answer:** {question.correct_option}\n"
    )
    if user_query.strip():
        prompt += f"\n**Student's Follow-Up Doubt:** {user_query.strip()}\n"
    return prompt


def get_or_generate_explanation(
    *,
    question: Question | BankQuestion,
    user,
    mode: str = "explain",
    user_query: str = "",
    api_key: str | None = None,
    client: genai.Client | None = None,
) -> tuple[str, bool]:
    """
    Return `(markdown_text, was_cached)`.

    Caches `mode="explain"` (without a custom follow-up query) in `Question.explanation`
    so repeat requests return in O(1) without calling Gemini.
    """
    if mode not in VALID_TUTOR_MODES:
        raise ValueError(f"Unsupported tutor mode: {mode}")

    clean_query = (user_query or "").strip()

    # O(1) DB cache hit for standard explanation
    if mode == "explain" and not clean_query and question.explanation.strip():
        return question.explanation, True

    resolved_key = api_key or getattr(settings, "GEMINI_API_KEY", None) or os.getenv("GEMINI_API_KEY")
    if client is None:
        if not resolved_key:
            raise TutorServiceError("GEMINI_API_KEY is not configured.")
        client = genai.Client(api_key=resolved_key)

    user_identity = getattr(user, "full_name", "") or getattr(user, "email", "Student")
    prompt = _build_tutor_prompt(
        question=question,
        user_identity=user_identity,
        mode=mode,
        user_query=clean_query,
    )

    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.3),
        )
        markdown_text = (getattr(response, "text", None) or "").strip()
        if not markdown_text:
            raise TutorServiceError("Gemini returned an empty response.")
    except TutorServiceError:
        raise
    except Exception as exc:
        logger.exception("AI Tutor generation failed for Question %s", question.pk)
        raise TutorServiceError(f"AI Tutor failed: {exc}") from exc

    if mode == "explain" and not clean_query:
        question.explanation = markdown_text
        question.save(update_fields=["explanation"])

    return markdown_text, False
