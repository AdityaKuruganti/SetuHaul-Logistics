"""Eval runner: infra failures (429, quota, timeout, outage) are SKIPPED, not failed and not passed. No network."""
from __future__ import annotations

import httpx
import pytest

from setuhaul.config import Settings
from setuhaul.llm.openrouter import OpenRouterModel
from tests.agent_rig import *  # noqa: F401,F403
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.evals.conftest import RESULTS, render_table
from tests.evals.infra import is_infra_code
from tests.evals.scenarios import SCENARIOS
from tests.evals.test_scenarios import run_real_scenario

SCEN = {s.name: s for s in SCENARIOS}


@pytest.mark.parametrize("code,infra", [
    ("LLM_HTTP_429", True), ("LLM_HTTP_402", True), ("LLM_HTTP_403", True), ("LLM_HTTP_401", True),
    ("LLM_HTTP_503", True), ("LLM_HTTP_500", True), ("LLM_TIMEOUT", True), ("LLM_NETWORK", True),
    ("LLM_HTTP_400", False), ("LLM_HTTP_404", False), ("LLM_BAD_RESPONSE", False), ("OTHER", False),
])
def test_infra_code_classification(code, infra):
    assert is_infra_code(code) is infra


def test_table_shows_skips_separately_and_rates_over_non_skipped():
    lines = render_table({"m1": {"a": True, "b": False, "c": None, "d": None}, "m2": {"a": None}})
    text = "\n".join(lines)
    assert "SKIP" in text and "pass" in text and "FAIL" in text
    assert "1/2 (2 skipped)" in lines[-1] and "n/a (1 skipped)" in lines[-1]


def _model(handler, **kw):
    s = Settings(llm_model_id="vendor/x", openrouter_api_key="sk-test", llm_retry_backoff_s=0, llm_max_retries=kw.pop("retries", 1), **kw)
    return OpenRouterModel(s, transport=httpx.MockTransport(handler))


def _timeout(req):
    raise httpx.ReadTimeout("slow", request=req)


@pytest.mark.parametrize("handler,reason", [
    (lambda r: httpx.Response(429, json={"error": "rate"}), "infra: 429"),
    (lambda r: httpx.Response(402, json={"error": "key limit exceeded"}), "infra: 402"),
    (lambda r: httpx.Response(403, json={"error": "key limit exceeded"}), "infra: 403"),
    (lambda r: httpx.Response(503, json={"error": "down"}), "infra: 503"),
    (_timeout, "infra: LLM_TIMEOUT"),
])
@pytest.mark.parametrize("scenario", ["delay_later_window", "driver_asks_for_a_person"])
def test_infra_failure_is_skipped_even_when_the_outage_escalation_would_pass(rig, handler, reason, scenario):
    mid = "_test_infra"
    with pytest.raises(pytest.skip.Exception) as exc:
        run_real_scenario(rig, SCEN[scenario], mid, _model(handler))
    assert exc.value.msg == reason
    assert RESULTS[mid][scenario] is None
    RESULTS.pop(mid, None)


def test_a_non_infra_error_is_a_failure_not_a_skip(rig):
    mid = "_test_noninfra"
    with pytest.raises(AssertionError):
        run_real_scenario(rig, SCEN["delay_later_window"], mid, _model(lambda r: httpx.Response(400, json={"error": "bad"})))
    assert RESULTS[mid]["delay_later_window"] is False
    RESULTS.pop(mid, None)
