"""Fault injection: replay serves a declared failure instead of a step's recorded output.
Run with `pytest sdk/python/tests`."""
import asyncio
import json
import os
import sys

import pytest

os.environ.setdefault("VEVAL_INTERNAL_ENDPOINT", "http://127.0.0.1:1")  # never reach the real API
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from veval._scenario_report import _run_payload  # noqa: E402
from veval import (  # noqa: E402
    FaultHttpError, RecordedStepError, ReplayFault, ReplayOptions, ScenarioItem, ScenarioOptions, StepData, StepOptions, StepType,
    TraceAssert, TraceData, VevalOptions, VevalSdk, VevalTestSdk,
)

FLIGHTS = '["AF123","BA456"]'


def recorded(name, inp, out, type):
    return StepData(step_id=name, name=name, type=type, input=inp, output=out, status="success")


def trace():
    """A recorded run: one flight search, then a model call that summarizes it."""
    return TraceData(trace_id="tr_faults", agent_name="travel", input="Paris", status="success", steps=[
        recorded("search_flights", "Paris", FLIGHTS, "tool"),
        recorded("summarize", f"flights: {FLIGHTS}", "Found AF123", "llm"),
    ])


def sdk():
    return VevalSdk(VevalOptions(api_key="test"))


def agent(retries):
    """The agent under test: retries the search up to `retries` times, then summarizes."""
    def run(ctx):
        attempt = 0
        while True:
            try:
                flights = ctx.track_step("search_flights", "Paris", lambda: "live")
                break
            except Exception:
                if attempt >= retries:
                    raise
                attempt += 1
        return ctx.track_step("summarize", f"flights: {flights}", lambda: "live")
    return run


def mocked(*faults, assertions=None):
    return ReplayOptions(mock_llm_responses=True, faults=list(faults), assertions=assertions or [])


def caught_from(fault):
    """What the first step call raised under this fault."""
    caught = []

    def run(ctx):
        try:
            ctx.track_step("search_flights", "Paris", lambda: "live")
        except Exception as ex:
            caught.append(ex)
        return ""
    sdk().replay(trace(), run, mocked(fault))
    return caught[0]


def test_timeout_on_first_call_retry_recovers_passes():
    result = sdk().replay(trace(), agent(2), mocked(
        ReplayFault.timeout("search_flights").times(1),
        assertions=[TraceAssert.max_attempts("search_flights", 2), TraceAssert.no_errors()]))

    assert result.outcome == "passed", result.failures
    assert result.output == "Found AF123"
    assert [r.fired for r in result.faults] == [1]
    assert result.fidelity.faulted == 1
    assert result.fidelity.unused == []
    faulted = result.replayed_context.steps[0]
    assert faulted.status == "error"
    assert faulted.metadata["_source"] == "fault"
    assert faulted.type == "tool"
    assert "1 fault injected" in result.summary


def test_timeout_without_retry_policy_fails():
    result = sdk().replay(trace(), agent(0), mocked(ReplayFault.timeout("search_flights").times(1)))

    assert result.outcome == "failed"
    assert any("Replay threw exception" in f and "Injected fault" in f for f in result.failures)


def test_timeout_raises_timeout_error():
    assert isinstance(caught_from(ReplayFault.timeout("search_flights")), TimeoutError)


def test_limited_fault_swallowed_without_retry_fails_on_unused_recording():
    def run(ctx):
        try:
            return ctx.track_step("search_flights", "Paris", lambda: "live")
        except Exception:
            return "Sorry, try later"
    result = sdk().replay(trace(), run, mocked(ReplayFault.timeout("search_flights").times(1)))

    assert result.outcome == "failed"
    assert any("never called" in f for f in result.failures)


def test_every_call_fault_with_fallback_that_ends_the_run_passes():
    def run(ctx):
        try:
            return ctx.track_step("search_flights", "Paris", lambda: "live")
        except FaultHttpError as ex:
            if ex.status_code == 503:
                return "Search is down, try later"
            raise
    result = sdk().replay(trace(), run, mocked(
        ReplayFault.http_error("search_flights", 503), assertions=[TraceAssert.no_errors()]))

    assert result.outcome == "passed", result.failures
    assert result.output == "Search is down, try later"
    assert len(result.fidelity.unused) == 2


def test_fallback_tool_not_in_recording_is_inconclusive_in_mocked_mode():
    def run(ctx):
        try:
            return ctx.track_step("search_flights", "Paris", lambda: "live")
        except FaultHttpError:
            return ctx.track_step("search_trains", "Paris", lambda: "live", StepOptions(type=StepType.TOOL))
    result = sdk().replay(trace(), run, mocked(ReplayFault.http_error("search_flights", 500)))

    assert result.outcome == "inconclusive"
    assert not result.passed
    assert result.inconclusive.step_name == "search_trains"
    assert result.inconclusive.reason == "after_fault"
    assert result.inconclusive.message.startswith(
        "Replay stopped at step 2 ('search_trains') after an injected fault (HTTP 500 on 'search_flights')")
    assert result.status == "inconclusive"


def test_after_fault_model_call_carrying_the_error_is_inconclusive_in_mocked_mode():
    def run(ctx):
        try:
            flights = ctx.track_step("search_flights", "Paris", lambda: "live")
        except Exception as ex:
            flights = f"error: {ex}"
        return ctx.track_step("summarize", f"flights: {flights}", lambda: "live")
    result = sdk().replay(trace(), run, mocked(ReplayFault.timeout("search_flights")))

    assert result.outcome == "inconclusive"
    assert result.inconclusive.step_name == "summarize"
    assert result.inconclusive.reason == "after_fault"
    assert "its input matches no unused recording of 'summarize'" in result.inconclusive.message
    assert "A mocked model step that receives the fault's error always stops here" in result.inconclusive.message
    assert "Replay live (live_model_steps)" in result.inconclusive.message


def test_live_replay_model_step_after_fault_runs_live():
    model_saw = []

    async def run(ctx):
        try:
            flights = await ctx.track_step_async("search_flights", "Paris", lambda: _value("live"))
        except Exception:
            flights = "unavailable"

        async def model():
            model_saw.append(flights)
            return "No flights right now"
        return await ctx.track_step_async("summarize", f"flights: {flights}", model)

    result = asyncio.run(sdk().replay_async(trace(), run, ReplayOptions(
        live_model_steps=True, faults=[ReplayFault.timeout("search_flights")])))

    assert result.outcome == "passed", result.failures
    assert model_saw == ["unavailable"]
    assert result.output == "No flights right now"


async def _value(v):
    return v


def test_rate_limit_carries_status_and_retry_after():
    caught = caught_from(ReplayFault.rate_limit("search_flights", 2))
    assert isinstance(caught, FaultHttpError)
    assert caught.status_code == 429
    assert caught.retry_after_seconds == 2
    assert caught.headers["Retry-After"] == "2"


def test_custom_exception_is_raised_as_built():
    class VendorError(Exception):
        pass
    caught = caught_from(ReplayFault.throw("search_flights", lambda: VendorError("vendor down")))
    assert isinstance(caught, VendorError)
    assert str(caught) == "vendor down"


def test_truncated_output_is_half_the_recorded_json_then_guard_retries():
    outputs = []

    def run(ctx):
        while True:
            raw = ctx.track_step("search_flights", "Paris", lambda: "live")
            outputs.append(raw)
            try:
                json.loads(raw)
            except ValueError:
                continue
            return ctx.track_step("summarize", f"flights: {raw}", lambda: "live")
    result = sdk().replay(trace(), run, mocked(
        ReplayFault.malformed("search_flights", "truncated").times(1),
        assertions=[TraceAssert.max_attempts("search_flights", 2), TraceAssert.no_errors()]))

    assert result.outcome == "passed", result.failures
    assert outputs == ['["AF123"', FLIGHTS]


def test_empty_and_returned_outputs():
    seen = []

    def run(ctx):
        seen.append(ctx.track_step("search_flights", "Paris", lambda: "live"))
        seen.append(ctx.track_step("search_flights", "Paris", lambda: "live"))
        return ""
    sdk().replay(trace(), run, mocked(
        ReplayFault.malformed("search_flights", "empty").times(1),
        ReplayFault.returns("search_flights", 42).times(1)))

    assert seen == ["", 42]


def test_empty_is_the_empty_value_of_the_recorded_json_type_and_none_without_a_recording():
    t = trace()
    t.steps[0].output = ["AF123"]
    t.steps[1].output = {"text": "Found AF123"}
    seen = []

    def run(ctx):
        seen.append(ctx.track_step("search_flights", "Paris", lambda: ["live"]))
        seen.append(ctx.track_step("summarize", "x", lambda: {"text": "live"}))
        seen.append(ctx.track_step("unrecorded", "q", lambda: "live"))
        return ""
    sdk().replay(t, run, mocked(
        ReplayFault.malformed("search_flights", "empty"),
        ReplayFault.malformed("summarize", "empty"),
        ReplayFault.malformed("unrecorded", "empty")))

    assert seen == [[], {}, None]


def test_truncated_never_splits_a_character():
    t = trace()
    t.steps[0].output = "a\U0001F600b"
    seen = []

    def run(ctx):
        seen.append(ctx.track_step("search_flights", "Paris", lambda: "live"))
        return ""
    sdk().replay(t, run, mocked(ReplayFault.malformed("search_flights", "truncated")))

    assert seen == ["a"]


def test_every_call_fault_still_fails_on_recordings_before_the_faulted_step():
    t = trace()
    t.steps.insert(0, recorded("load_profile", "Paris", "frequent flyer", "tool"))

    # A regression drops load_profile; the fault on search_flights must not excuse it.
    def run(ctx):
        try:
            return ctx.track_step("search_flights", "Paris", lambda: "live")
        except FaultHttpError:
            return "Search is down"
    result = sdk().replay(t, run, mocked(ReplayFault.http_error("search_flights", 503)))

    assert result.outcome == "failed"
    assert len(result.failures) == 1
    assert "never called 1 recorded step(s)" in result.failures[0]
    assert "'load_profile' (recorded step 1)" in result.failures[0]


def test_fault_that_never_fires_fails_the_replay():
    result = sdk().replay(trace(), agent(0), mocked(ReplayFault.timeout("book_hotel")))

    assert result.outcome == "failed"
    assert len(result.failures) == 1
    assert result.failures[0].startswith(
        "Fault not triggered: Timeout on 'book_hotel' never fired: the agent never called 'book_hotel'")
    assert not result.faults[0].triggered


def test_when_input_faults_only_matching_calls():
    result = sdk().replay(trace(), agent(0), mocked(ReplayFault.timeout("search_flights").when_input("Rome")))

    assert len(result.failures) == 1
    assert "none of the 1 call(s) of 'search_flights' matched it" in result.failures[0]


def test_on_call_skips_earlier_calls():
    t = trace()
    t.steps.insert(1, recorded("search_flights", "Paris", FLIGHTS, "tool"))

    def run(ctx):
        ctx.track_step("search_flights", "Paris", lambda: "live")
        try:
            ctx.track_step("search_flights", "Paris", lambda: "live")
        except TimeoutError:
            ctx.track_step("search_flights", "Paris", lambda: "live")
        return ctx.track_step("summarize", f"flights: {FLIGHTS}", lambda: "live")
    result = sdk().replay(t, run, mocked(ReplayFault.timeout("search_flights").on_call(2).times(1)))

    assert result.outcome == "passed", result.failures
    assert [s.status for s in result.replayed_context.steps] == ["success", "error", "success", "success"]


def test_max_attempts_too_many_retries_fails():
    result = sdk().replay(trace(), agent(5), mocked(
        ReplayFault.timeout("search_flights").times(3), assertions=[TraceAssert.max_attempts("search_flights", 2)]))

    assert result.failures == [
        "MaxAttempts: expected at most 2 attempt(s) of 'search_flights' (its first failed call and retries with the same input), got 4"]


def test_max_attempts_step_that_never_failed_fails():
    result = sdk().replay(trace(), agent(0), ReplayOptions(
        mock_llm_responses=True, assertions=[TraceAssert.max_attempts("search_flights", 2)]))

    assert len(result.failures) == 1
    assert "never failed" in result.failures[0]


def test_faults_without_mocked_or_live_replay_raise():
    with pytest.raises(ValueError, match="mocked or live replay"):
        sdk().replay(trace(), agent(0), ReplayOptions(faults=[ReplayFault.timeout("search_flights")]))


def test_description_names_kind_step_and_scope():
    assert ReplayFault.http_error("book", 503).times(2).description == "HTTP 503 on 'book' (first 2 calls)"
    assert ReplayFault.rate_limit("llm").description == "Rate limit (429, Retry-After 1s) on 'llm'"
    assert ReplayFault.returns("parse", 42).description == "Returned value on 'parse'"
    with pytest.raises(ValueError):
        ReplayFault.http_error("book", 200)


def test_recorded_failure_replays_as_a_failure_so_the_retry_gets_the_next_recording():
    # Production: the first search failed with a 429, the retry succeeded.
    t = trace()
    failed = recorded("search_flights", "Paris", None, "tool")
    failed.status = "error"
    failed.error = "429 rate limited"
    t.steps.insert(0, failed)
    first = []

    def run(ctx):
        try:
            flights = ctx.track_step("search_flights", "Paris", lambda: "live")
        except Exception as ex:
            first.append(ex)
            flights = ctx.track_step("search_flights", "Paris", lambda: "live")
        return ctx.track_step("summarize", f"flights: {flights}", lambda: "live")
    result = sdk().replay(t, run, ReplayOptions(
        mock_llm_responses=True,
        # The served failure is the recording's, not the code under test's, so no_errors still passes.
        assertions=[TraceAssert.max_attempts("search_flights", 2), TraceAssert.no_errors()]))

    assert result.outcome == "passed", result.failures
    assert isinstance(first[0], RecordedStepError)
    assert str(first[0]) == "Step 'search_flights' failed in the recorded run: 429 rate limited"
    assert [s.status for s in result.replayed_context.steps] == ["error", "success", "success"]
    assert result.fidelity.unused == []


def test_recorded_failure_carries_the_recorded_type_and_status():
    t = trace()
    failed = recorded("search_flights", "Paris", None, "tool")
    failed.status = "error"
    failed.error = "rate limited"
    failed.metadata = {"_error_type": "RateLimitError", "_http_status": 429}
    t.steps.insert(0, failed)
    first = []

    def run(ctx):
        try:
            flights = ctx.track_step("search_flights", "Paris", lambda: "live")
        except RecordedStepError as ex:
            first.append(ex)
            flights = ctx.track_step("search_flights", "Paris", lambda: "live")
        return ctx.track_step("summarize", f"flights: {flights}", lambda: "live")
    result = sdk().replay(t, run, ReplayOptions(mock_llm_responses=True))

    assert result.outcome == "passed", result.failures
    assert first[0].recorded_error_type == "RateLimitError"
    assert first[0].recorded_status == 429
    assert str(first[0]) == "Step 'search_flights' failed in the recorded run with RateLimitError (HTTP 429): rate limited"
    assert result.replayed_context.steps[0].metadata["_http_status"] == 429


def test_a_failed_step_records_its_exception_type_and_http_status():
    class ApiError(Exception):
        def __init__(self, status_code):
            super().__init__("unavailable")
            self.status_code = status_code

    from veval import VevalExecutionContext
    ctx = VevalExecutionContext("tr")

    def boom():
        raise ApiError(503)
    with pytest.raises(ApiError):
        ctx.track_step("fetch", "x", boom)
    assert ctx.steps[0].metadata["_error_type"] == "ApiError"
    assert ctx.steps[0].metadata["_http_status"] == 503


def test_no_errors_still_counts_a_step_that_ran_and_failed():
    from veval import VevalExecutionContext
    ctx = VevalExecutionContext("tr")

    def bug():
        raise RuntimeError("bug")
    with pytest.raises(RuntimeError):
        ctx.track_step("format", "x", bug)
    assert "format" in asyncio.run(TraceAssert.no_errors().evaluate_async(ctx))


def test_max_attempts_counts_only_retries_with_the_failed_calls_input():
    # Three searches for different cities; the first fails once and is retried once.
    t = TraceData(trace_id="tr_cities", agent_name="travel", status="success", steps=[
        recorded("search_flights", "Paris", "AF123", "tool"),
        recorded("search_flights", "Rome", "AZ1", "tool"),
        recorded("search_flights", "Oslo", "SK2", "tool"),
    ])

    def run(ctx):
        for city in ("Paris", "Rome", "Oslo"):
            try:
                ctx.track_step("search_flights", city, lambda: "live")
            except Exception:
                ctx.track_step("search_flights", city, lambda: "live")
        return "done"
    result = sdk().replay(t, run, mocked(
        ReplayFault.timeout("search_flights").times(1), assertions=[TraceAssert.max_attempts("search_flights", 2)]))

    assert result.outcome == "passed", result.failures


def test_max_attempts_below_one_raises():
    with pytest.raises(ValueError):
        TraceAssert.max_attempts("search_flights", 0)


def test_builders_return_copies_so_a_base_fault_is_not_reconfigured():
    base = ReplayFault.http_error("book", 503)
    once = base.times(1)
    thrice = base.times(3).on_call(2).when_input("x")

    assert base.count is None
    assert base.from_call == 1
    assert base.has_input is False
    assert once.count == 1
    assert once.has_input is False
    assert thrice.count == 3
    assert thrice.from_call == 2
    assert thrice.input == "x"
    assert thrice.description == "HTTP 503 on 'book' (first 3 calls, from call 2, matching input)"


def test_live_replay_after_fault_a_diverged_non_model_step_stops_instead_of_being_served():
    t = trace()
    t.steps.insert(1, recorded("rank_results", FLIGHTS, "AF123", "custom"))

    async def run(ctx):
        try:
            flights = await ctx.track_step_async("search_flights", "Paris", lambda: _value("live"))
        except Exception as ex:
            flights = f"error: {ex}"
        best = await ctx.track_step_async("rank_results", flights, lambda: _value("live"))
        return await ctx.track_step_async("summarize", f"flights: {best}", lambda: _value("live"))

    result = asyncio.run(sdk().replay_async(t, run, ReplayOptions(
        live_model_steps=True, faults=[ReplayFault.timeout("search_flights")])))

    assert result.outcome == "inconclusive"
    assert result.inconclusive.step_name == "rank_results"
    assert result.inconclusive.reason == "after_fault"
    assert result.inconclusive.message.startswith(
        "Live replay stopped at step 2 ('rank_results') after an injected fault")


def test_every_call_fault_scoped_to_an_input_does_not_excuse_recordings_it_never_targeted():
    # Recorded: search(Rome), search(Paris), summarize. The fault fails every call for Rome only.
    t = trace()
    t.steps.insert(0, recorded("search_flights", "Rome", '["AZ1"]', "tool"))

    # A regression: after Rome fails, the agent gives up instead of searching Paris.
    def run(ctx):
        try:
            return ctx.track_step("search_flights", "Rome", lambda: "live")
        except FaultHttpError:
            return "No flights"
    result = sdk().replay(t, run, mocked(ReplayFault.http_error("search_flights", 503).when_input("Rome")))

    assert result.outcome == "failed"
    assert len(result.failures) == 1
    # Skipping summarize is the fallback; skipping Paris, which the fault never targets, is the regression.
    assert "never called 1 recorded step(s)" in result.failures[0]
    assert "'search_flights' (recorded step 2)" in result.failures[0]


def test_an_agent_that_raises_before_the_faulted_step_reports_only_the_exception():
    def run(ctx):
        raise RuntimeError("config missing")
    result = sdk().replay(trace(), run, mocked(ReplayFault.timeout("search_flights")))

    assert result.failures == ["Replay threw exception: config missing"]


# --- Faults in scenarios -------------------------------------------------------------------------------------------

def replay_sdk():
    return VevalTestSdk(VevalOptions(api_key="test")).with_replay(trace())




def test_scenario_faults_apply_to_trace_backed_items_and_are_reported():
    result = replay_sdk().run_scenario(
        "travel", agent(1), [TraceAssert.max_attempts("search_flights", 2)],
        [ScenarioItem(name="recovers", trace_id="tr_faults")],
        ScenarioOptions(faults=[ReplayFault.timeout("search_flights").times(1)]))

    assert result.passed, result.summary
    assert [f.fired for f in result.results[0].faults] == [1]
    assert _run_payload(result, "synthetic")["results"][0]["faults"] == [
        {"description": "Timeout on 'search_flights' (first call)", "step_name": "search_flights", "fired": 1}]


def test_scenario_item_faults_add_to_scenario_faults():
    result = replay_sdk().run_scenario(
        "travel", agent(2), [],
        [ScenarioItem(trace_id="tr_faults", faults=[ReplayFault.http_error("search_flights", 503).times(1)])],
        ScenarioOptions(faults=[ReplayFault.timeout("search_flights").times(1)]))

    assert result.passed, result.summary
    assert [f.fired for f in result.results[0].faults] == [1, 1]


def test_scenario_inconclusive_after_fault_fails_the_run_whatever_the_allowance():
    def run(ctx):
        try:
            return ctx.track_step("search_flights", "Paris", lambda: "live")
        except FaultHttpError:
            return ctx.track_step("search_trains", "Paris", lambda: "live", StepOptions(type=StepType.TOOL))
    result = replay_sdk().run_scenario(
        "travel", run, [],
        [ScenarioItem(name="fallback", trace_id="tr_faults", faults=[ReplayFault.http_error("search_flights", 500)])],
        ScenarioOptions(max_inconclusive_rate=1))

    assert not result.passed
    assert result.inconclusive_count == 1
    assert result.inconclusive_after_fault_count == 1
    assert result.inconclusive_rate == 0
    assert result.stayed_on_path_rate is None
    assert result.results[0].inconclusive_after_fault
    assert result.summary == (
        "failed: inconclusive after a fault — 0 passed, 0 failed, 0 inconclusive, 1 inconclusive after a fault")
    payload = _run_payload(result, "synthetic")
    assert payload["inconclusive_count"] == 1
    assert payload["inconclusive_after_fault_count"] == 1
    assert payload["results"][0]["inconclusive"]["reason"] == "after_fault"


def test_scenario_synthetic_item_with_faults_fails():
    result = replay_sdk().run_scenario(
        "travel", agent(0), [],
        [ScenarioItem(name="synthetic", input="Paris", faults=[ReplayFault.timeout("search_flights")])])

    assert len(result.results[0].failures) == 1
    assert "needs a trace-backed item" in result.results[0].failures[0]
