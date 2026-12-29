from django.urls import path
from roadmap.views import (
    get_today_session, get_session_questions, submit_session, get_session_review,
    list_solved_sessions, prepare_next_session, request_another_session,
)

urlpatterns = [
    path("today", get_today_session, name="session-today"),
    path("request-another", request_another_session, name="session-request-another"),
    path("solved", list_solved_sessions, name="session-solved"),
    path("<uuid:session_id>/questions", get_session_questions, name="session-questions"),
    path("<uuid:session_id>/submit", submit_session, name="session-submit"),
    path("<uuid:session_id>/prepare-next", prepare_next_session, name="session-prepare-next"),
    path("<uuid:session_id>/review", get_session_review, name="session-review"),
]
