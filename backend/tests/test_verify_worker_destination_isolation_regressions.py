"""The isolated verifier must not target an operator's unrelated worker."""

import json
import os

from backend.tests.test_deep_evidence_supervisors import verifier
from scripts import verify


def test_verifier_discards_operator_worker_readiness_destination(verifier, monkeypatch):
    operator_destination = "rr-text-dev-operator-session@localhost"
    monkeypatch.setenv("ROUND_ROBIN_WORKER_READY_DESTINATION", operator_destination)
    launches = []
    original_launch = verify.subprocess.Popen
    original_readiness = verify.urlopen

    def launch(command, **kwargs):
        launches.append((list(command), dict(kwargs["env"])))
        return original_launch(command, **kwargs)

    def readiness(*args, **kwargs):
        api_environment = next(environment for command, environment in launches if "uvicorn" in command)
        worker_command, worker_environment = next((command, environment) for command, environment in launches if "celery" in command)
        # Model the runtime proof's queue and exact-node contract. The isolated
        # worker uses Celery's default node name; the operator destination is
        # unrelated even though this worker consumes the verifier's own queue.
        worker_name = (worker_command[worker_command.index("--hostname") + 1]
                       if "--hostname" in worker_command else "celery@isolated-verification-host")
        assert api_environment["ROUND_ROBIN_TASK_QUEUE"] == worker_environment["ROUND_ROBIN_TASK_QUEUE"]
        destination = api_environment.get("ROUND_ROBIN_WORKER_READY_DESTINATION")
        if destination is not None and destination != worker_name:
            raise OSError("The isolated worker cannot acknowledge an unrelated operator destination")
        return original_readiness(*args, **kwargs)

    monkeypatch.setattr(verify.subprocess, "Popen", launch)
    monkeypatch.setattr(verify, "urlopen", readiness)

    assert verify.main() == 0
    assert len(launches) == 3 and verifier["ready_calls"] == 1
    assert all("ROUND_ROBIN_WORKER_READY_DESTINATION" not in environment for _, environment in launches)
    assert all("ROUND_ROBIN_WORKER_READY_DESTINATION" not in environment for _, environment in verifier["commands"])
    queues = {environment["ROUND_ROBIN_TASK_QUEUE"] for _, environment in launches}
    assert len(queues) == 1 and next(iter(queues)).startswith("rr_verify_")
    assert os.environ["ROUND_ROBIN_WORKER_READY_DESTINATION"] == operator_destination
    assert any(command == ["pnpm", "test:e2e"] for command, _ in verifier["commands"])
    assert verifier["disposed"] and any("DROP SCHEMA" in statement for statement in verifier["sql"])
    assert json.loads(verifier["output"].read_text())["all_checks_passed"]
