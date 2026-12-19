"""The document visibility rule shared by vector and graph retrieval."""

from typing import Any

from qdrant_client.http import models


def allows_document(metadata: dict[str, Any], school_code: str, course_code: str) -> bool:
    school = str(metadata.get("school_code") or "").strip()
    course = str(metadata.get("course_code") or "").strip()
    return ((not school or school == "10") and not course) or (
        school == school_code and (not course or course == course_code)
    )


def qdrant_document_filter(school_code: str, course_code: str) -> models.Filter:
    school_key = "metadata.school_code"
    course_key = "metadata.course_code"
    empty_school = models.IsEmptyCondition(is_empty=models.PayloadField(key=school_key))
    empty_course = models.IsEmptyCondition(is_empty=models.PayloadField(key=course_key))
    matching_school = models.FieldCondition(key=school_key, match=models.MatchValue(value=school_code))
    matching_course = models.FieldCondition(key=course_key, match=models.MatchValue(value=course_code))
    general_school = models.FieldCondition(key=school_key, match=models.MatchValue(value="10"))
    return models.Filter(should=[
        models.Filter(must=[models.Filter(should=[empty_school, general_school]), empty_course]),
        models.Filter(must=[matching_school, empty_course]),
        models.Filter(must=[matching_school, matching_course]),
    ])
