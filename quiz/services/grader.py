import random
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Sum

from quiz.models import BankQuestion, Document, Question, ScheduledExam, Subject, TestAttempt, UserProfile

VALID_OPTIONS = {"A", "B", "C", "D"}


@dataclass(frozen=True)
class GradingResult:
    attempt: TestAttempt
    score: int
    total_questions: int
    accuracy_percent: float


def select_question_ids(
    all_ids: list[int],
    count: int | None,
    shuffle: bool,
) -> list[int]:
    """
    Select `count` question IDs from `all_ids` without SQL ORDER BY RANDOM().

    Uses a partial Fisher-Yates shuffle in O(K) time when `shuffle=True`.
    """
    n = len(all_ids)
    if n == 0:
        return []

    k = n if count is None or count >= n else max(1, count)
    if not shuffle:
        return all_ids[:k]

    pool = list(all_ids)
    for i in range(k):
        j = random.randrange(i, n)
        pool[i], pool[j] = pool[j], pool[i]
    return pool[:k]


def _update_user_telemetry(user, total_questions: int) -> None:
    """Update UserProfile test/accuracy telemetry atomically after a TestAttempt."""
    profile, _ = UserProfile.objects.get_or_create(user=user)
    agg = TestAttempt.objects.filter(user=user).aggregate(
        total_score=Sum("score"),
        total_qs=Sum("total_questions"),
    )
    total_score = agg["total_score"] or 0
    total_qs = agg["total_qs"] or 0
    profile.total_tests_taken += 1
    profile.total_questions_solved += total_questions
    profile.average_accuracy = round((total_score / total_qs) * 100, 2) if total_qs else 0.0
    profile.save(update_fields=["total_tests_taken", "total_questions_solved", "average_accuracy"])


def grade_attempt(
    document: Document,
    user,
    submitted_answers: dict[str, str],
    question_ids: list[int] | None = None,
    mode: str = "exam",
    time_taken_seconds: int = 0,
    negative_marking: float = 0.0,
) -> GradingResult:
    """
    Grade a user's submitted answers against a Document's questions in O(N) time.

    Loads `{question_id: correct_option}` into a Python hash map in one query,
    evaluates all answers in a single pass, and persists a TestAttempt atomically.
    """
    qs = document.questions.all()
    if question_ids is not None:
        qs = qs.filter(id__in=question_ids)

    answer_key: dict[str, str] = {
        str(qid): correct
        for qid, correct in qs.values_list("id", "correct_option")
    }

    score = 0
    normalized_answers: dict[str, str] = {}

    for qid_str, correct_option in answer_key.items():
        choice = str(submitted_answers.get(qid_str, "")).strip().upper()
        if choice in VALID_OPTIONS:
            normalized_answers[qid_str] = choice
            if choice == correct_option:
                score += 1
        else:
            normalized_answers[qid_str] = ""

    total_questions = len(answer_key)
    accuracy_percent = round((score / total_questions) * 100, 2) if total_questions else 0.0

    with transaction.atomic():
        attempt = TestAttempt.objects.create(
            user=user,
            document=document,
            mode=mode if mode in {"exam", "practice"} else "exam",
            score=score,
            total_questions=total_questions,
            negative_marking=float(negative_marking or 0.0),
            time_taken_seconds=max(0, int(time_taken_seconds)),
            user_answers=normalized_answers,
        )
        _update_user_telemetry(user, total_questions)

    return GradingResult(
        attempt=attempt,
        score=score,
        total_questions=total_questions,
        accuracy_percent=accuracy_percent,
    )


def grade_subject_attempt(
    subject: Subject,
    user,
    submitted_answers: dict[str, str],
    question_ids: list[int] | None = None,
    mode: str = "exam",
    time_taken_seconds: int = 0,
    negative_marking: float = 0.0,
    scheduled_exam: ScheduledExam | None = None,
    tab_switch_count: int = 0,
) -> GradingResult:
    """Grade a Subject Bank test attempt in O(N) time and save TestAttempt."""
    qs = subject.bank_questions.all()
    if question_ids is not None:
        qs = qs.filter(id__in=question_ids)

    answer_key: dict[str, str] = {
        str(qid): correct
        for qid, correct in qs.values_list("id", "correct_option")
    }

    score = 0
    normalized_answers: dict[str, str] = {}
    for qid_str, correct_option in answer_key.items():
        choice = str(submitted_answers.get(qid_str, "")).strip().upper()
        if choice in VALID_OPTIONS:
            normalized_answers[qid_str] = choice
            if choice == correct_option:
                score += 1
        else:
            normalized_answers[qid_str] = ""

    total_questions = len(answer_key)
    accuracy_percent = round((score / total_questions) * 100, 2) if total_questions else 0.0

    with transaction.atomic():
        attempt = TestAttempt.objects.create(
            user=user,
            document=None,
            subject=subject,
            scheduled_exam=scheduled_exam,
            mode=mode if mode in {"exam", "practice"} else "exam",
            score=score,
            total_questions=total_questions,
            negative_marking=float(negative_marking or 0.0),
            tab_switch_count=max(0, int(tab_switch_count)),
            time_taken_seconds=max(0, int(time_taken_seconds)),
            user_answers=normalized_answers,
        )
        _update_user_telemetry(user, total_questions)

    return GradingResult(
        attempt=attempt,
        score=score,
        total_questions=total_questions,
        accuracy_percent=accuracy_percent,
    )


def get_all_review_items(attempt: TestAttempt) -> list[dict]:
    """Return all questions in `attempt` (Document or Subject Bank) with review metadata."""
    model_cls = BankQuestion if attempt.subject_id and not attempt.document_id else Question

    if attempt.user_answers:
        attempt_qids = [int(qid) for qid in attempt.user_answers.keys() if str(qid).isdigit()]
        questions_map = model_cls.objects.in_bulk(attempt_qids)
        questions = [questions_map[qid] for qid in attempt_qids if qid in questions_map]
    elif attempt.document_id:
        questions = list(attempt.document.questions.all())
    elif attempt.subject_id:
        questions = list(attempt.subject.bank_questions.all())
    else:
        questions = []

    items: list[dict] = []
    for question in questions:
        qid_str = str(question.id)
        chosen = attempt.user_answers.get(qid_str) or ""
        items.append(
            {
                "question": question,
                "chosen": chosen,
                "chosen_text": question.options.get(chosen, "") if chosen else "",
                "correct_text": question.options.get(question.correct_option, ""),
                "is_correct": chosen == question.correct_option,
            }
        )
    return items


def get_incorrect_review_items(attempt: TestAttempt) -> list[dict]:
    """Return ONLY the questions answered incorrectly (or left unanswered) in `attempt`."""
    return [item for item in get_all_review_items(attempt) if not item["is_correct"]]
