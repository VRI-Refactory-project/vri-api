"""V2-069: an interpreter reads the ratings and feedback Deaf users gave their own sessions."""

from django.db.models import Count, Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import permissions, serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import IsInterpreter
from apps.realtime.models import SessionFeedback
from apps.realtime.ratings import deaf_completed_session_feedback

from .models import InterpreterProfile

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


class InterpreterFeedbackSerializer(serializers.ModelSerializer):
    """What the interpreter sees of one piece of feedback.

    Deliberately leaves out who wrote it and any request or session ids: the interpreter learns what
    to improve, not who to look for.
    """

    session_type = serializers.SerializerMethodField()
    session_date = serializers.SerializerMethodField()

    class Meta:
        model = SessionFeedback
        fields = (
            "id",
            "rating",
            "comment",
            "accuracy_comment",
            "clarity_comment",
            "category",
            "issues",
            "session_type",
            "session_date",
            "created_at",
        )
        read_only_fields = fields

    def get_session_type(self, obj):
        return obj.video_session.service_request.get_specialisation_required_display()

    def get_session_date(self, obj):
        video = obj.video_session
        when = video.ended_at or video.connected_at or obj.created_at
        return when.date().isoformat()


def _whole_number(request, name, *, default, low, high):
    raw = request.query_params.get(name)
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValidationError({name: "Must be a whole number."}) from None
    if not low <= value <= high:
        raise ValidationError({name: f"Must be between {low} and {high}."})
    return value


@extend_schema(
    tags=["Interpreter Profile Management"],
    summary="Ratings and feedback Deaf users gave the signed-in interpreter",
    description=(
        "Newest first. Only feedback on the authenticated interpreter's own completed sessions is "
        "returned, and it never says who wrote it. `summary` counts all of it; `rating`, `limit` and "
        "`offset` only change which entries are listed."
    ),
    parameters=[
        OpenApiParameter(
            "rating", int, description="Only entries with this rating (1-5)."
        ),
        OpenApiParameter(
            "limit",
            int,
            description=f"Entries to return (1-{MAX_LIMIT}, default {DEFAULT_LIMIT}).",
        ),
        OpenApiParameter("offset", int, description="Entries to skip."),
    ],
)
class InterpreterFeedbackListView(APIView):
    """GET /api/v1/interpreters/me/feedback/"""

    permission_classes = (permissions.IsAuthenticated, IsInterpreter)

    def get(self, request):
        rating = _whole_number(request, "rating", default=None, low=1, high=5)
        limit = _whole_number(
            request, "limit", default=DEFAULT_LIMIT, low=1, high=MAX_LIMIT
        )
        offset = _whole_number(request, "offset", default=0, low=0, high=10**9)

        # The signed-in interpreter is the only scope there is: nothing in the request can widen it.
        profile = InterpreterProfile.objects.filter(user=request.user).first()
        mine = (
            deaf_completed_session_feedback().filter(interpreter=profile)
            if profile
            else SessionFeedback.objects.none()
        )

        counts = mine.aggregate(
            total=Count("id"),
            with_comment=Count(
                "id",
                filter=~Q(comment="")
                | ~Q(accuracy_comment="")
                | ~Q(clarity_comment=""),
            ),
            **{f"r{n}": Count("id", filter=Q(rating=n)) for n in range(1, 6)},
        )
        total = counts["total"]
        distribution = {str(n): counts[f"r{n}"] for n in range(1, 6)}
        average = (
            round(sum(n * distribution[str(n)] for n in range(1, 6)) / total, 2)
            if total
            else None
        )

        listed = mine if rating is None else mine.filter(rating=rating)
        newest_first = listed.select_related("video_session__service_request").order_by(
            "-created_at", "-id"
        )
        end = offset + limit
        page = newest_first[offset:end]
        return Response(
            {
                "summary": {
                    "average_rating": average,
                    "total": total,
                    "with_comment": counts["with_comment"],
                    "distribution": distribution,
                },
                "count": listed.count(),
                "results": InterpreterFeedbackSerializer(page, many=True).data,
            }
        )
