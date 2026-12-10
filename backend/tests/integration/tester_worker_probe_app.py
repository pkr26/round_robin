"""Unpaid prefork witness on the real production worker app."""

import json, os
from pathlib import Path
from round_robin.worker.app import celery_app


@celery_app.task(name="tester.fix20.witness", ignore_result=True)
def witness(value):
    (Path(os.environ["TESTER_WITNESSES"]) / (value + ".json")).write_text(
        json.dumps({"value": value, "pid": os.getpid(), "parent_pid": os.getppid()})
    )
