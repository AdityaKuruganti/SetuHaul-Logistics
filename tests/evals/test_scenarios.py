"""B9 scenario evals. Two modes over the same scenarios:

* scripted-fake (always runs): the fake LLM is scripted to the correct tool path, which tests the harness, the graph
  and every "must happen / must never happen" assertion.
* real models (marker llm_eval, skipped unless LLM_EVAL_MODEL_IDS and credentials are configured): the model decides;
  assertions are on tool calls and DB end state only.
"""
from __future__ import annotations

import pytest

from setuhaul.config import get_settings
from setuhaul.llm import ScriptedFakeModel, build_model, llm_configured
from tests.agent_rig import *  # noqa: F401,F403
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.evals.conftest import RESULTS
from tests.evals.infra import InfraProbe
from tests.evals.scenarios import SCENARIOS


def play(rig, scenario, model_for_turn):
    ctx = scenario.setup(rig)
    results = []
    for turn in scenario.turns(ctx):
        if turn.before:
            turn.before(rig, ctx)
        results.append(rig.run(model_for_turn(turn), ctx[turn.who], turn.text))
    scenario.check(rig, ctx, results)
    return results


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_scenario_with_the_scripted_correct_path(rig, scenario):
    models = []

    def fake(turn):
        m = ScriptedFakeModel(turn.steps)
        models.append((turn, m))
        return m

    play(rig, scenario, fake)
    RESULTS.setdefault("scripted-fake", {})[scenario.name] = True
    for turn, m in models:  # the script was followed exactly: no unused steps
        assert m.remaining == 0, (scenario.name, turn.text)


EVAL_MODELS = get_settings().llm_eval_model_ids


@pytest.mark.llm_eval
@pytest.mark.parametrize("model_id", EVAL_MODELS or ["<none configured>"])
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_scenario_with_a_real_model(rig, scenario, model_id):
    settings = get_settings()
    if not EVAL_MODELS or not llm_configured(settings):
        pytest.skip("set LLM_EVAL_MODEL_IDS and OPENROUTER_API_KEY (or Bedrock access) to run the real-model evals")
    run_real_scenario(rig, scenario, model_id, build_model(settings, model_id=model_id))


def run_real_scenario(rig, scenario, model_id, model):
    """Pass / fail the scenario, or pytest.skip it when the LLM call failed for an infra reason (429, quota, timeout)."""
    probe = InfraProbe(model)

    def skip_if_infra():
        if probe.infra_code:
            RESULTS.setdefault(model_id, {})[scenario.name] = None
            pytest.skip(f"infra: {probe.infra_code.removeprefix('LLM_HTTP_')}")

    try:
        play(rig, scenario, lambda turn: probe)
    except AssertionError:
        skip_if_infra()
        RESULTS.setdefault(model_id, {})[scenario.name] = False
        raise
    skip_if_infra()  # a "pass" reached only through the outage escalation is vacuous
    RESULTS.setdefault(model_id, {})[scenario.name] = True
