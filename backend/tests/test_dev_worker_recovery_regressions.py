"""Development supervision policy with a fake clock and no native processes."""

from contextlib import nullcontext
import signal
from types import SimpleNamespace

from hypothesis import HealthCheck, Phase, given, settings, strategies as st
import pytest

from scripts import dev


@pytest.fixture
def supervisor(monkeypatch):
    state = {"now": 0.0, "launches": [], "events": [], "handlers": {}, "ready_calls": 0, "worker_attempts": 0}
    monkeypatch.setattr(dev.sys, "argv", ["dev", "--skip-services"])
    monkeypatch.setattr(dev, "validate_local_targets", lambda _environment: None)
    monkeypatch.setattr(dev, "available", lambda _port: True)

    def launch(command, **kwargs):
        assert kwargs["start_new_session"] is True
        assert kwargs["env"]["ROUND_ROBIN_PAID_ACCESS"] == "0"
        assert kwargs["env"]["ROUND_ROBIN_EXECUTION_MODE"] == "simulated"
        role = "worker" if "celery" in command else "api" if "uvicorn" in command else "dispatcher" if "round_robin.dispatcher.service" in command else "web"
        if role == "worker":
            state["worker_attempts"] += 1
            if state.get("fail_replacement") and state["worker_attempts"] > 1:
                state["events"].append(("launch_error", state["now"]))
                raise OSError("PRIVATE_RESTART_SENTINEL")
            if "ROUND_ROBIN_WORKER_READY_DESTINATION" in kwargs["env"]:
                assert command[command.index("--hostname") + 1] == kwargs["env"]["ROUND_ROBIN_WORKER_READY_DESTINATION"]
        process = SimpleNamespace(pid=800000 + len(state["launches"]), returncode=None)
        process.poll = lambda: process.returncode
        record = SimpleNamespace(role=role, process=process, at=state["now"], environment=kwargs["env"], command=list(command))
        state["launches"].append(record)
        state["events"].append(("launch", process.pid, role, state["now"]))
        if state.get("on_launch"):
            state["on_launch"](record)
        return process

    def stop(signum=signal.SIGTERM):
        state["handlers"][signum]()

    def sleep(seconds):
        assert 0 < seconds <= .3
        if not state.get("freeze_clock"):
            state["now"] += seconds
        assert state["now"] < 10000, "The synthetic supervisor did not settle"
        if state.get("on_tick"):
            state["on_tick"]()
        else:
            stop()

    def cleanup(processes):
        owned = list(processes)
        state["events"].append(("cleanup", tuple(process.pid for process in owned), state["now"]))
        if state.get("on_cleanup"):
            state["on_cleanup"](owned)

    def readiness(*_args, **kwargs):
        state["ready_calls"] += 1
        assert 0 < kwargs["timeout"] <= 1
        if state.get("readiness"):
            return state["readiness"](kwargs["timeout"])
        # The real backend's 200 now includes a proved text worker. No body is
        # required by the supervisor, preserving the HTTP status contract.
        return nullcontext(SimpleNamespace(status=200))

    monkeypatch.setattr(dev, "subprocess", SimpleNamespace(run=lambda *_args, **_kwargs: None, Popen=launch))
    monkeypatch.setattr(dev, "signal", SimpleNamespace(SIGINT=signal.SIGINT, SIGTERM=signal.SIGTERM, signal=state["handlers"].__setitem__))
    monkeypatch.setattr(dev, "time", SimpleNamespace(monotonic=lambda: state["now"], sleep=sleep))
    monkeypatch.setattr(dev, "terminate_owned", cleanup)
    monkeypatch.setattr(dev, "urlopen", readiness)
    state["stop"] = stop
    state["workers"] = lambda: [record for record in state["launches"] if record.role == "worker"]
    return state


@pytest.mark.parametrize("returncode", [0, 1])
def test_worker_restart_cleans_its_old_group_and_keeps_original_siblings(supervisor, returncode):
    state = supervisor

    def tick():
        workers = state["workers"]()
        if len(workers) == 1:
            workers[0].process.returncode = returncode
        else:
            state["events"].append(("stop", state["now"]))
            state["stop"]()

    state["on_tick"] = tick
    assert dev.main() == 0
    assert len(state["launches"]) == 5
    old_worker, replacement = state["workers"]()
    old_cleanup = next(index for index, event in enumerate(state["events"]) if event[:2] == ("cleanup", (old_worker.process.pid,)))
    replacement_launch = next(index for index, event in enumerate(state["events"]) if event[:2] == ("launch", replacement.process.pid))
    stop = next(index for index, event in enumerate(state["events"]) if event[0] == "stop")
    assert old_cleanup < replacement_launch < stop
    assert [event for event in state["events"][:stop] if event[0] == "cleanup"] == [state["events"][old_cleanup]]
    siblings = [record.process.pid for record in state["launches"][:4] if record.role != "worker"]
    assert set(state["events"][-1][1]) == {*siblings, replacement.process.pid}
    destinations = {record.environment["ROUND_ROBIN_WORKER_READY_DESTINATION"] for record in state["launches"]}
    assert len(destinations) == 1
    assert next(iter(destinations)).startswith("rr-text-dev-") and next(iter(destinations)).endswith("@localhost")
    for record in state["workers"]():
        assert "--hostname" in record.command
        assert record.command[record.command.index("--hostname") + 1] == record.environment["ROUND_ROBIN_WORKER_READY_DESTINATION"]


@pytest.mark.parametrize("failures", [8, 40])
@pytest.mark.parametrize("returncode", [0, 1])
def test_repeated_worker_crashes_have_positive_backoff_that_reaches_a_finite_cap(supervisor, failures, returncode):
    state = supervisor

    def launch(record):
        if record.role == "worker" and state["worker_attempts"] > 1:
            record.process.returncode = returncode

    def tick():
        if len(state["workers"]()) >= failures + 1:
            state["stop"]()
        else:
            state["workers"]()[0].process.returncode = returncode

    state.update(on_launch=launch, on_tick=tick)
    assert dev.main() == 0
    workers = state["workers"]()
    assert len(workers) == failures + 1
    cleanups = {event[1][0]: event[2] for event in state["events"] if event[0] == "cleanup" and len(event[1]) == 1}
    for index, (old, new) in enumerate(zip(workers, workers[1:])):
        delay = new.at - cleanups[old.process.pid]
        expected = (1, 2, 4, 8, 16, 30)[min(index, 5)]
        assert expected <= delay + 1e-8 <= expected + .3 + 1e-8
    assert len([record for record in state["launches"] if record.role != "worker"]) == 3


def test_a_worker_stable_for_a_minute_resets_the_restart_delay(supervisor):
    state = supervisor

    def tick():
        workers = state["workers"]()
        if len(workers) == 1:
            workers[0].process.returncode = 1
        elif len(workers) == 2 and state["now"] - workers[1].at >= 60:
            workers[1].process.returncode = 1
        elif len(workers) == 3:
            state["stop"]()

    state["on_tick"] = tick
    assert dev.main() == 0
    workers = state["workers"]()
    second_cleanup = next(event[2] for event in state["events"] if event[:2] == ("cleanup", (workers[1].process.pid,)))
    assert 1 <= workers[2].at - second_cleanup + 1e-8 <= 1.3 + 1e-8


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("during_cleanup", [False, True])
def test_stop_during_worker_cleanup_or_backoff_prevents_a_replacement(supervisor, signum, during_cleanup):
    state = supervisor

    def cleanup(owned):
        if len(owned) == 1 and during_cleanup:
            state["stop"](signum)

    def tick():
        if any(event[0] == "cleanup" for event in state["events"]):
            state["stop"](signum)
        else:
            state["workers"]()[0].process.returncode = 1

    state.update(on_cleanup=cleanup, on_tick=tick)
    assert dev.main() == 0
    assert len(state["launches"]) == 4
    assert len(state["events"][-1][1]) == 3


def test_replacement_launch_failure_exits_with_owned_siblings_cleaned(supervisor, capsys):
    state = supervisor
    state.update(fail_replacement=True, on_tick=lambda: setattr(state["workers"]()[0].process, "returncode", 1))
    assert dev.main() == 1
    assert len(state["launches"]) == 4 and state["worker_attempts"] == 2
    assert len(state["events"][-1][1]) == 3
    assert "PRIVATE_RESTART_SENTINEL" not in capsys.readouterr().err


@pytest.mark.parametrize("role", ["api", "dispatcher", "web"])
def test_nonworker_exit_remains_fatal_while_a_worker_restart_is_pending(supervisor, role):
    state = supervisor

    def tick():
        if any(event[0] == "cleanup" for event in state["events"]):
            next(record for record in state["launches"] if record.role == role).process.returncode = 7
        else:
            state["workers"]()[0].process.returncode = 1

    state["on_tick"] = tick
    assert dev.main() == 7
    assert len(state["launches"]) == 4
    assert len(state["events"][-1][1]) == 3


def test_initial_worker_exit_is_fatal_without_a_restart(supervisor, capsys):
    state = supervisor
    state["on_launch"] = lambda record: setattr(record.process, "returncode", 3) if record.role == "worker" else None
    assert dev.main() == 3
    assert state["ready_calls"] == 0
    assert len(state["launches"]) == 4 and len(state["events"][-1][1]) == 4
    assert "Round Robin local workspace:" not in capsys.readouterr().out


def test_pending_worker_readiness_obeys_the_outer_deadline(supervisor, capsys):
    state = supervisor

    def not_ready(timeout):
        state["now"] += min(.8, timeout)
        raise OSError("The backend cannot prove its worker")

    state.update(readiness=not_ready, on_tick=lambda: None)
    assert dev.main() == 1
    assert 0 < state["ready_calls"] <= 60 and state["now"] <= 15.0 + 1e-8
    assert len(state["events"][-1][1]) == 4
    assert "Round Robin local workspace:" not in capsys.readouterr().out


def test_frozen_synthetic_clock_still_has_a_finite_readiness_attempt_limit(supervisor):
    state = supervisor
    state.update(freeze_clock=True, readiness=lambda _timeout: nullcontext(SimpleNamespace(status=503)), on_tick=lambda: None)
    assert dev.main() == 1
    assert state["ready_calls"] == 60
    assert len(state["events"][-1][1]) == 4


def test_success_that_arrives_after_the_startup_deadline_cannot_advertise_readiness(supervisor, capsys):
    state = supervisor

    def late(_timeout):
        state["now"] = 15.1
        return nullcontext(SimpleNamespace(status=200))

    state["readiness"] = late
    assert dev.main() == 1
    assert len(state["events"][-1][1]) == 4
    assert "Round Robin local workspace:" not in capsys.readouterr().out


@settings(max_examples=12, deadline=None, derandomize=True, phases=(Phase.generate,),
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(failures=st.integers(min_value=1, max_value=12), returncode=st.sampled_from([0, 1, -9, 137]),
       signum=st.sampled_from([signal.SIGINT, signal.SIGTERM]))
def test_recurring_worker_failure_preserves_ownership_backoff_and_siblings(supervisor, failures, returncode, signum):
    state = supervisor
    # Hypothesis reuses the function-scoped fixture. Its closures resolve this
    # same state object, and signal.signal holds this exact dictionary's bound
    # __setitem__, so reset every example without replacing either identity.
    handlers, stop, workers = state["handlers"], state["stop"], state["workers"]
    handlers.clear()
    state.clear()
    state.update(now=0.0, launches=[], events=[], handlers=handlers, ready_calls=0, worker_attempts=0,
                 stop=stop, workers=workers)

    def launch(record):
        if record.role == "worker" and state["worker_attempts"] > 1:
            record.process.returncode = returncode

    def tick():
        if len(state["workers"]()) == failures + 1:
            state["events"].append(("stop", signum, state["now"]))
            state["stop"](signum)
        else:
            state["workers"]()[0].process.returncode = returncode

    state.update(on_launch=launch, on_tick=tick)
    assert dev.main() == 0
    generations = state["workers"]()
    assert len(generations) == failures + 1
    siblings = [record for record in state["launches"] if record.role != "worker"]
    assert [record.role for record in siblings] == ["api", "dispatcher", "web"]
    assert all(record.at == 0 and record.process.returncode is None for record in siblings)
    assert len(state["launches"]) == failures + 4
    stop_index = next(index for index, event in enumerate(state["events"]) if event[0] == "stop")
    assert state["events"][stop_index][1] == signum
    assert all(event[0] != "launch" for event in state["events"][stop_index + 1:])
    for index, (old, new) in enumerate(zip(generations, generations[1:])):
        old_cleanup_index = next(position for position, event in enumerate(state["events"])
                                 if event[:2] == ("cleanup", (old.process.pid,)))
        replacement_index = next(position for position, event in enumerate(state["events"])
                                 if event[:2] == ("launch", new.process.pid))
        assert old_cleanup_index < replacement_index < stop_index
        elapsed = new.at - state["events"][old_cleanup_index][2]
        expected = (1, 2, 4, 8, 16, 30)[min(index, 5)]
        assert 0 < expected <= elapsed + 1e-8 <= expected + .3 + 1e-8
    before_stop_cleanup = [event for event in state["events"][:stop_index] if event[0] == "cleanup"]
    assert len(before_stop_cleanup) == failures and all(len(event[1]) == 1 for event in before_stop_cleanup)
    assert set(state["events"][-1][1]) == {*(record.process.pid for record in siblings), generations[-1].process.pid}
