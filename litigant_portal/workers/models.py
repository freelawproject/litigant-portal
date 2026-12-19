import uuid

from django.db import models

from litigant_portal.app.models.base import BaseModel
from litigant_portal.workers.types import ChatIntent, ChatTurnStatus


class ChatTurn(BaseModel):
    """
    One submission and its execution status. Messages hold the conversation
    content. The inherited created_at records when the person submitted it.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # The two unique indexes below already lead with these foreign keys.
    thread = models.ForeignKey(
        "ChatThread",
        on_delete=models.CASCADE,
        related_name="turns",
        db_index=False,
    )
    sequence = models.PositiveBigIntegerField()
    # Scope retries to the original submitter, even for a new conversation.
    # Ownership follows thread.identity when an anonymous account merges.
    submitted_by = models.ForeignKey(
        "UserIdentity",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_index=False,
    )
    submission_id = models.UUIDField()
    intent = models.CharField(max_length=16, choices=ChatIntent.choices)
    client_timezone = models.CharField(max_length=255, blank=True)
    language = models.CharField(max_length=35)
    status = models.CharField(
        max_length=16,
        choices=ChatTurnStatus.choices,
        default=ChatTurnStatus.QUEUED,
    )
    # Set before the submission transaction commits. Queue cleanup can
    # remove the job independently of the conversation.
    job_id = models.BigIntegerField(unique=True, null=True, blank=True)
    worker_host = models.CharField(max_length=255, blank=True)
    worker_id = models.UUIDField(null=True, blank=True)

    class Meta:
        app_label = "app"
        ordering = ["thread_id", "sequence"]
        constraints = [
            models.UniqueConstraint(
                fields=["submitted_by", "submission_id"],
                name="unique_chat_submission",
            ),
            models.UniqueConstraint(
                fields=["thread", "sequence"],
                name="unique_chat_turn_sequence",
            ),
            models.UniqueConstraint(
                fields=["thread"],
                condition=models.Q(
                    status__in=[
                        ChatTurnStatus.RUNNING,
                        ChatTurnStatus.STOPPING,
                    ]
                ),
                name="one_active_chat_turn_per_thread",
            ),
        ]
