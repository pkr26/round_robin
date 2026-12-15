import os

from celery import Celery

from round_robin.providers.base import MAX_STAGE_TIMEOUT_SECONDS


# The model-call task's envelope moves with the stage timeouts (prompt-context-engineering-1, docs-eng-failure-ops-7;
# IMPROVEMENT_PLAN 4.5; FAILURE_HANDLING.md "Ordinary model-call deadline"). A call's deadline is at most its stage's
# timeout, and also at most what is left of the task's soft limit after the receipt's persistence and cleanup, so the
# soft limit holds the longest call, the time the task may spend before it (claim, packet, authorization and bounded
# database waits) and the receipt; the hard limit leaves the receipt room after a soft-limit interrupt; and Redis
# redelivers a task only well after its hard limit.
#: Seconds the receipt's persistence may use after a call (three attempts within about 20 seconds).
PERSISTENCE_SECONDS = 20
#: Seconds of cleanup after the receipt.
CLEANUP_SECONDS = 5
#: Seconds a model-call task may spend before its call without shortening the call's deadline.
PRE_CALL_ALLOWANCE_SECONDS = 155
#: A call whose task has less than this left for it yields without sending, and a fresh task takes the step.
MINIMUM_CALL_SECONDS = 30
#: Each lock wait of a model-call task's claim and receipt is bounded on PostgreSQL (lock_timeout), so a stalled lock
#: makes the task yield or retry its receipt instead of using up its time (docs-eng-failure-ops-7).
WORKER_LOCK_TIMEOUT_SECONDS = 5
MODEL_CALL_SOFT_TIME_LIMIT = int(MAX_STAGE_TIMEOUT_SECONDS) + PRE_CALL_ALLOWANCE_SECONDS + PERSISTENCE_SECONDS + CLEANUP_SECONDS
MODEL_CALL_TIME_LIMIT = MODEL_CALL_SOFT_TIME_LIMIT + 30
#: Advance and finalize make no provider call and keep the short envelope, set on each task (worker/tasks.py).
ORDINARY_SOFT_TIME_LIMIT, ORDINARY_TIME_LIMIT = 115, 120
#: Longer than every task's hard limit; the database's ownership and the reconciler stay authoritative either way.
VISIBILITY_TIMEOUT = 4 * MODEL_CALL_TIME_LIMIT

celery_app = Celery("round_robin", broker=os.environ.get("ROUND_ROBIN_BROKER_URL", "redis://127.0.0.1:6379/0"), include=["round_robin.worker.tasks", "round_robin.worker.research_tasks"])
celery_app.conf.update(
    task_serializer="json", accept_content=["json"], result_serializer="json",
    task_ignore_result=True, task_acks_late=True, task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1, task_soft_time_limit=MODEL_CALL_SOFT_TIME_LIMIT, task_time_limit=MODEL_CALL_TIME_LIMIT,
    broker_transport_options={"visibility_timeout": VISIBILITY_TIMEOUT, "socket_connect_timeout": 3, "socket_timeout": 3},
    broker_connection_retry_on_startup=True, broker_connection_max_retries=3,
    task_publish_retry=False, task_track_started=False,
    worker_hijack_root_logger=False, task_default_queue=os.environ.get("ROUND_ROBIN_TASK_QUEUE", "round_robin"),
)
