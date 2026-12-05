"""Phase 4b: cache keys and modes, without a database."""
from __future__ import annotations

import pytest

from backend.src.agents.generator.app_model import AppModelRegistry, PageObject
from backend.src.authoring import cache
from backend.src.authoring import settings as authoring_settings_mod
from backend.src.authoring.acp.backend import AcpBackend
from backend.src.authoring.acp.settings import AcpSettings
from backend.src.authoring.api_backend import ApiBackend
from backend.src.authoring.types import AgentInfo, BackendInfo

INFO = BackendInfo(backend="acp", auth_mode="local_user_cli", agent=AgentInfo("claude-agent-acp", "0.114.0"),
                   prompt_template_hashes={"plan": "p1", "generate": "g1"})
CARD = {"test_id": "TC-1", "title": "t", "description": "d", "traceability": [{"type": "chunk", "logical_id": "REQ-a"}]}


def _registry(locator="page.getByTestId('t')"):
    r = AppModelRegistry()
    r.pages["CartPage"] = PageObject(name="CartPage", url_pattern="/cart", locators={"total": locator})
    return r


def _plan(info=INFO, **over):
    args = dict(feature_area="checkout", doc_version="2.4", top_k=15, knowledge="k1")
    args.update(over)
    return cache.plan_key(info, **args)


def _spec(info=INFO, **over):
    args = dict(test_card=CARD, registry=_registry(), code_version="1.0")
    args.update(over)
    return cache.spec_key(info, **args)


def _info(**over):
    base = dict(backend="acp", auth_mode="local_user_cli", agent=INFO.agent, model_id=None,
                prompt_template_hashes={"plan": "p1", "generate": "g1"})
    base.update(over)
    return BackendInfo(**base)


def test_same_inputs_same_key_and_every_input_matters_for_plans():
    assert _plan() == _plan() and len(_plan()) == 64
    changed = {
        "feature_area": _plan(feature_area="cart"),
        "doc_version": _plan(doc_version="2.5"),  # a new requirements version
        "top_k": _plan(top_k=5),
        "knowledge": _plan(knowledge="k2"),  # a requirement or bug changed
        "template": _plan(_info(prompt_template_hashes={"plan": "p2", "generate": "g1"})),
        "backend": _plan(_info(backend="headless-claude")),
        "agent": _plan(_info(agent=AgentInfo("claude-agent-acp", "0.115.0"))),
        "model": _plan(_info(model_id="m2")),
    }
    assert len({_plan(), *changed.values()}) == len(changed) + 1, "each input must change the key"


def test_every_input_matters_for_specs():
    changed = {
        "card": _spec(test_card={**CARD, "description": "edited by a human"}),
        "registry": _spec(registry=_registry("page.getByTestId('other')")),  # the live app model changed
        "env version": _spec(code_version="1.1"),  # a new deployment
        "template": _spec(_info(prompt_template_hashes={"plan": "p1", "generate": "g2"})),
        "model": _spec(_info(model_id="m2")),
    }
    assert _spec() == _spec()
    assert len({_spec(), *changed.values()}) == len(changed) + 1


def test_plan_template_change_does_not_invalidate_specs_and_vice_versa():
    assert _spec(_info(prompt_template_hashes={"plan": "CHANGED", "generate": "g1"})) == _spec()
    assert _plan(_info(prompt_template_hashes={"plan": "p1", "generate": "CHANGED"})) == _plan()


@pytest.mark.parametrize("mode,api,acp", [("agent", False, True), ("all", True, True), ("off", False, False)])
def test_cache_modes(monkeypatch, mode, api, acp):
    monkeypatch.setattr(authoring_settings_mod.authoring_settings, "cache", mode)
    assert authoring_settings_mod.cache_enabled("api") is api
    assert authoring_settings_mod.cache_enabled("acp") is acp
    assert authoring_settings_mod.cache_enabled("headless-claude") is acp


def test_default_mode_leaves_the_api_path_unchanged():
    assert authoring_settings_mod.AuthoringSettings().cache == "agent"


async def test_backends_report_prompt_template_hashes_for_the_key():
    api = await ApiBackend().describe()
    acp = await AcpBackend(AcpSettings()).describe()
    for info in (api, acp):
        assert set(info.prompt_template_hashes) == {"plan", "generate"}
        assert all(len(h) == 64 for h in info.prompt_template_hashes.values())
    # the two backends use different prompts, so their entries can never collide
    assert api.prompt_template_hashes != acp.prompt_template_hashes
