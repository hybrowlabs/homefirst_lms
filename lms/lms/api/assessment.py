# Copyright (c) 2026, FOSS United and contributors
# For license information, please see license.txt

"""Assessment API: create, update and submit an assessment (an LMS Quiz).

    create_assessment  — new LMS Quiz, with new or existing LMS Questions
    update_assessment  — change quiz settings and/or replace its question list
    submit_assessment  — one learner attempt, graded here on the server

Authoring runs as the caller, so LMS Quiz / LMS Question permissions apply
(System Manager, Moderator, Course Creator).

`quiz_summary` (what the LMS player calls) grades from the `is_correct` flags
the browser sends. `submit_assessment` ignores any such flag: it reads the
answer key from the LMS Question and decides correctness itself, then files the
attempt through the same `create_submission` / `save_progress_after_quiz` path.

Question item accepted by `questions` (create and update):
    "QTS-2026-00001"                                       existing question, 1 mark
    {"question": "QTS-2026-00001", "marks": 2}             existing question
    {"type": "Choices", "question": "<text>", "marks": 1,
     "options": [{"text": "A", "is_correct": 1, "explanation": ""}, ...]}   2-4 options
    {"type": "User Input", "question": "<text>", "marks": 1,
     "possibilities": ["answer", ...]}                                       1-4 answers
    {"type": "Open Ended", "question": "<text>", "marks": 5}
"""

import json
import re

import frappe
from frappe import _
from frappe.utils import cint, flt

from lms.lms.doctype.lms_quiz.lms_quiz import (
	_save_file,
	check_input_answers,
	create_submission,
	save_progress_after_quiz,
)

QUESTION_TYPES = ("Choices", "User Input", "Open Ended")
# LMS Question carries option_1..4 / possibility_1..4 in this version.
QUESTION_FIELDS_MAX = 4

# Settings a caller may set. name, owner and total_marks belong to LMS.
QUIZ_FIELDS = (
	"title",
	"course",
	"lesson",
	"passing_percentage",
	"max_attempts",
	"duration",
	"show_answers",
	"show_submission_history",
	"shuffle_questions",
	"limit_questions_to",
	"enable_negative_marking",
	"marks_to_cut",
)


def _loads(value, label):
	"""REST callers send JSON arguments as strings."""
	if isinstance(value, str):
		try:
			return json.loads(value)
		except ValueError:
			frappe.throw(_("Invalid {0}.").format(label), frappe.ValidationError)
	return value


def _new_question(spec: dict):
	qtype = spec.get("type")
	if qtype not in QUESTION_TYPES:
		frappe.throw(
			_("Question type must be one of: {0}").format(", ".join(QUESTION_TYPES)),
			frappe.ValidationError,
		)
	if not spec.get("question"):
		frappe.throw(_("Question text is required."), frappe.ValidationError)

	doc = frappe.new_doc("LMS Question")
	doc.question = spec["question"]
	doc.type = qtype

	if qtype == "Choices":
		options = spec.get("options") or []
		if len(options) > QUESTION_FIELDS_MAX:
			frappe.throw(
				_("A question can have at most {0} options.").format(QUESTION_FIELDS_MAX),
				frappe.ValidationError,
			)
		for i, option in enumerate(options, start=1):
			doc.set(f"option_{i}", option.get("text"))
			doc.set(f"is_correct_{i}", cint(option.get("is_correct")))
			doc.set(f"explanation_{i}", option.get("explanation"))
	elif qtype == "User Input":
		possibilities = spec.get("possibilities") or []
		if len(possibilities) > QUESTION_FIELDS_MAX:
			frappe.throw(
				_("A question can have at most {0} possible answers.").format(QUESTION_FIELDS_MAX),
				frappe.ValidationError,
			)
		for i, answer in enumerate(possibilities, start=1):
			doc.set(f"possibility_{i}", answer)

	doc.insert()
	return doc


def _question_rows(questions) -> list[dict]:
	"""Resolve a `questions` payload to LMS Quiz Question rows, creating the new ones."""
	questions = _loads(questions, _("questions"))
	if not isinstance(questions, list):
		frappe.throw(_("questions must be a list."), frappe.ValidationError)

	rows = []
	for spec in questions:
		if isinstance(spec, str):
			spec = {"question": spec}
		if not isinstance(spec, dict):
			frappe.throw(_("Invalid question."), frappe.ValidationError)

		if spec.get("type"):
			name = _new_question(spec).name
		else:
			name = spec.get("question")
			if not name or not frappe.db.exists("LMS Question", name):
				frappe.throw(_("LMS Question {0} not found.").format(name), frappe.DoesNotExistError)

		rows.append({"question": name, "marks": cint(spec.get("marks")) or 1})
	return rows


def _summary(quiz) -> dict:
	return {
		"name": quiz.name,
		"title": quiz.title,
		"total_marks": quiz.total_marks,
		"passing_percentage": quiz.passing_percentage,
		"questions": [{"question": row.question, "marks": row.marks, "type": row.type} for row in quiz.questions],
	}


@frappe.whitelist(methods=["POST"])
def create_assessment(
	title,
	passing_percentage,
	questions,
	course=None,
	lesson=None,
	max_attempts=None,
	duration=None,
	show_answers=None,
	show_submission_history=None,
	shuffle_questions=None,
	limit_questions_to=None,
	enable_negative_marking=None,
	marks_to_cut=None,
):
	"""Create an assessment with its questions.

	Returns the quiz name, title, total_marks, passing_percentage and its question rows.
	"""
	frappe.has_permission("LMS Quiz", "create", throw=True)

	values = {
		"title": title,
		"passing_percentage": passing_percentage,
		"course": course,
		"lesson": lesson,
		"max_attempts": max_attempts,
		"duration": duration,
		"show_answers": show_answers,
		"show_submission_history": show_submission_history,
		"shuffle_questions": shuffle_questions,
		"limit_questions_to": limit_questions_to,
		"enable_negative_marking": enable_negative_marking,
		"marks_to_cut": marks_to_cut,
	}
	quiz = frappe.new_doc("LMS Quiz")
	quiz.update({k: v for k, v in values.items() if v is not None})
	for row in _question_rows(questions):
		quiz.append("questions", row)
	quiz.insert()
	return _summary(quiz)


@frappe.whitelist(methods=["POST"])
def update_assessment(assessment, values=None, questions=None):
	"""Update an assessment.

	Args:
		assessment: LMS Quiz name.
		values: Object of settings to change; keys limited to QUIZ_FIELDS.
		questions: When given, replaces the whole question list. Omit to keep it.
	"""
	if not frappe.db.exists("LMS Quiz", assessment):
		frappe.throw(_("Assessment {0} does not exist.").format(assessment), frappe.DoesNotExistError)

	values = _loads(values, _("values")) or {}
	if not isinstance(values, dict):
		frappe.throw(_("values must be an object."), frappe.ValidationError)
	unknown = set(values) - set(QUIZ_FIELDS)
	if unknown:
		frappe.throw(_("Cannot update: {0}").format(", ".join(sorted(unknown))), frappe.ValidationError)

	quiz = frappe.get_doc("LMS Quiz", assessment)
	quiz.update(values)
	if questions is not None:
		quiz.set("questions", [])
		for row in _question_rows(questions):
			quiz.append("questions", row)
	quiz.save()
	return _summary(quiz)


def _choice_is_correct(question, answers: list) -> bool:
	"""Right only if every filled option the learner picked is correct and every correct
	option was picked. Picking nothing is never right."""
	picked = False
	for i in range(1, QUESTION_FIELDS_MAX + 1):
		option = question.get(f"option_{i}")
		if not option:
			continue
		selected = option in answers
		picked = picked or selected
		if selected != bool(question.get(f"is_correct_{i}")):
			return False
	return picked


@frappe.whitelist(methods=["POST"])
def submit_assessment(assessment, answers):
	"""Submit one attempt for the logged-in user and grade it.

	Args:
		assessment: LMS Quiz name.
		answers: List of {"question_name": <LMS Question>, "answer": [<option text(s)>
			or [<typed answer>]]}. A bare string works as a one-item answer.

	Returns score, score_out_of, percentage, passing_percentage, passed,
	is_open_ended and the submission name. Open Ended answers score 0 until graded.
	"""
	answers = _loads(answers, _("answers"))
	if not isinstance(answers, list):
		frappe.throw(_("answers must be a list."), frappe.ValidationError)

	quiz = frappe.db.get_value(
		"LMS Quiz",
		assessment,
		[
			"name",
			"total_marks",
			"passing_percentage",
			"lesson",
			"course",
			"enable_negative_marking",
			"marks_to_cut",
		],
		as_dict=True,
	)
	if not quiz:
		frappe.throw(_("Assessment {0} does not exist.").format(assessment), frappe.DoesNotExistError)

	quiz_questions = {
		row.question: row
		for row in frappe.get_all(
			"LMS Quiz Question",
			filters={"parent": assessment},
			fields=["question", "marks", "question_detail", "type"],
		)
	}

	results = []
	seen = set()
	is_open_ended = False
	for item in answers:
		if not isinstance(item, dict) or item.get("question_name") not in quiz_questions:
			frappe.throw(_("Invalid answer submitted."), frappe.ValidationError)
		name = item["question_name"]
		if name in seen:
			frappe.throw(_("Question {0} answered more than once.").format(name), frappe.ValidationError)
		seen.add(name)

		given = item.get("answer")
		given = [given] if isinstance(given, str) else (given or [])
		given = [a if isinstance(a, str) else "" for a in given]

		row = quiz_questions[name]
		if row.type == "Open Ended":
			is_open_ended = True
			correct = False
			marks = 0
			answer = re.sub(
				r'<img[^>]*src\s*=\s*["\'](?=data:)(.*?)["\']', _save_file, given[0] if given else ""
			)
		else:
			if row.type == "User Input":
				correct = bool(given and check_input_answers(name, given[0]))
			else:
				correct = _choice_is_correct(frappe.get_cached_doc("LMS Question", name), given)
			marks = row.marks if correct else (-cint(quiz.marks_to_cut) if quiz.enable_negative_marking else 0)
			answer = ", ".join(given)

		results.append(
			{
				"question": row.question_detail,
				"question_name": name,
				"answer": answer,
				"is_correct": 1 if correct else 0,
				"marks": marks,
				"marks_out_of": row.marks,
			}
		)

	submission = create_submission(assessment, results, quiz.total_marks, quiz.passing_percentage)
	percentage = flt(submission.percentage)
	if quiz.lesson and quiz.course:
		save_progress_after_quiz(quiz, percentage)

	return {
		"submission": submission.name,
		"score": submission.score,
		"score_out_of": quiz.total_marks,
		"percentage": percentage,
		"passing_percentage": quiz.passing_percentage,
		"passed": percentage >= cint(quiz.passing_percentage),
		"is_open_ended": is_open_ended,
	}
