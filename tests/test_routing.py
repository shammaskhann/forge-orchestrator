import json
import random

import pytest

from forge.contract import AdapterCapabilities, HealthCheckResult
from forge.db import DB
from forge.integrations.contract import (
    Health,
    HealthState,
    IntegrationDefinition,
    ModelInfo,
    RuntimeCapabilities,
    Support,
)
from forge.integrations.routing import Failure, Needs, Offer, RoutingPolicy, preview, record, route

YES = Support.YES


def runtime(name, **kw):
    base = dict(
        id=name, kind="agent_runtime", workspace_read=YES, workspace_write=YES, structured_output=YES,
        streaming=YES, command_execution=Support.NO, receives_code=True,
    )  # fmt: skip
    return Offer(**base | kw)


def api_model(name="api", model="m", **kw):
    base = dict(
        id=name, kind="model_provider", model=model, workspace_read=Support.NO,
        workspace_write=Support.NO, structured_output=YES, context_limit=100_000, receives_code=True,
    )  # fmt: skip
    return Offer(**base | kw)


def run(needs=None, offers=(), **policy):
    return route(needs or Needs(), list(offers), RoutingPolicy(**policy))


def why(result, key):
    found = next(c for c in result.candidates if key in (c.id, f"{c.id}/{c.model}"))
    return found.eligible, found.reason


def test_editing_never_goes_to_a_text_api():
    result = run(Needs(workspace_write=True), [api_model(), runtime("claude")], preferred=["api"])
    assert result.chosen == "claude" and result.fallback_from is None
    assert why(result, "api")[0] is False and "text API" in why(result, "api")[1]
    assert run(Needs(workspace_write=True), [api_model()]).chosen is None
    reader = runtime("ro", workspace_write=Support.NO)
    assert "cannot edit" in why(run(Needs(workspace_write=True), [reader]), "ro")[1]


def test_unknown_support_counts_as_no_and_says_so():
    result = run(Needs(tool_calling=True), [api_model(tool_calling=Support.UNKNOWN)])
    assert result.chosen is None and "not known" in why(result, "api")[1]
    assert run(Needs(tool_calling=True), [api_model(tool_calling=YES)]).chosen == "api/m"


def test_modalities():
    result = run(Needs(modalities=["text", "image"]), [api_model()])
    assert result.chosen is None and "image" in why(result, "api")[1]


def test_context_limit():
    needs = Needs(context_tokens=5000)
    assert run(needs, [api_model(context_limit=1000)]).chosen is None
    unknown = api_model(context_limit=None)
    assert run(needs, [unknown]).chosen is None
    allowed = run(needs, [unknown], allow_unknown_context_models=True)
    assert allowed.chosen == "api/m" and "unknown" in why(allowed, "api")[1]
    assert run(needs, [runtime("claude")]).chosen == "claude"
    assert run(needs, [runtime("claude")], allow_unknown_context_runtimes=False).chosen is None


def test_sensitive_projects():
    offers = [api_model("a", receives_code=False), api_model("b"), api_model("c")]
    result = run(Needs(allowed_providers=["a", "c"]), offers)
    assert result.chosen == "c/m"
    assert "may not receive" in why(result, "a")[1] and "allowed providers" in why(result, "b")[1]
    assert run(Needs(allowed_providers=[]), offers).chosen is None
    assert run(Needs(carries_code=False), offers[:1]).chosen == "a/m"


def test_a_pin_is_honoured_or_fails():
    offers = [runtime("claude"), runtime("opencode", available=False, unavailable_reason="not installed")]
    assert run(Needs(pin="claude"), offers, preferred=["opencode"]).chosen == "claude"
    for pin, words in (("opencode", "not installed"), ("gemini", "not one of")):
        result = run(Needs(pin=pin), offers)
        assert result.chosen is None and result.fallback_from is None and words in result.reason
    assert run(Needs(pin="api/m", workspace_write=True), [api_model(), runtime("claude")]).chosen is None


def test_fallback_is_recorded_and_needs_permission():
    offers = [runtime("claude", cooling_down=True), runtime("opencode")]
    result = run(offers=offers, preferred=["claude"])
    assert (result.chosen, result.fallback_from) == ("opencode", "claude")
    assert "rate limit" in why(result, "opencode")[1]
    refused = run(offers=offers, preferred=["claude"], allow_fallback=False)
    assert refused.chosen is None and "does not allow a fallback" in refused.reason


def test_previous_failures():
    offers = [runtime("claude"), runtime("opencode")]
    needs = Needs(failures=[Failure(target="claude", reason="timed out")])
    result = run(needs, offers)
    assert (result.chosen, result.fallback_from) == ("opencode", "claude")
    assert "timed out" in result.reason and why(result, "claude")[0] is False
    assert run(needs, offers, allow_fallback=False).chosen is None


def test_ordering():
    offers = [api_model("a", quality="economy"), api_model("b", quality="high"), api_model("c")]
    assert run(Needs(quality="high"), offers).chosen == "b/m"
    assert [c.id for c in run(Needs(quality="balanced"), offers).candidates] == ["b", "c", "a"]
    priced = [
        api_model("a", quality="economy"),
        api_model("b", quality="economy", input_price=2, output_price=4),
        api_model("c", quality="economy", input_price=1, output_price=1, latency_ms=900),
    ]
    assert [c.id for c in run(Needs(quality="economy"), priced).candidates] == ["c", "b", "a"]
    slow = [api_model("a"), api_model("b", latency_ms=500), api_model("c", latency_ms=100)]
    assert [c.id for c in run(offers=slow).candidates] == ["c", "b", "a"]
    assert run(offers=slow, preferred=["a"]).chosen == "a/m"


def test_the_order_of_the_offers_does_not_matter():
    offers = [api_model("b"), api_model("a"), runtime("z", cooling_down=True), runtime("y")]
    first = run(offers=offers)
    for seed in range(10):
        random.Random(seed).shuffle(offers)
        assert run(offers=offers) == first
    with pytest.raises(ValueError):
        run(offers=[runtime("y"), runtime("y")])


def test_offers_from_definitions():
    definition = IntegrationDefinition(id="p", kind="model_provider", enabled=True, receives_code=True)
    model = ModelInfo(id="m", context_limit=10, input_price=1)
    offer = Offer.from_model(definition, model, Health(state=HealthState.AUTH_REQUIRED))
    assert offer.key == "p/m" and not offer.available and offer.workspace_write == Support.NO
    assert offer.tool_calling == Support.UNKNOWN and offer.receives_code
    off = definition.model_copy(update={"enabled": False})
    assert not Offer.from_model(off, model).available
    engine = AdapterCapabilities(
        engine="claude", structured_output=True, streaming=True, tool_approval_controls=True,
        usage_reporting=True, session_continuation=False, cancellation=True, file_editing=True,
        authentication_modes=[],
    )  # fmt: skip
    offer = Offer.from_runtime(
        "claude", RuntimeCapabilities(engine=engine, workspace_write=True),
        HealthCheckResult(engine="claude", healthy=False, installed=False), receives_code=True,
    )  # fmt: skip
    assert offer.workspace_write == YES and offer.command_execution == Support.NO and not offer.available


def test_record_and_preview(tmp_path):
    db = DB(tmp_path / "forge.db")
    result = preview(Needs(), [runtime("claude")], RoutingPolicy())
    assert db.all("SELECT * FROM routing_decisions") == []
    record(db, None, None, result)
    row = db.one("SELECT * FROM routing_decisions")
    assert row["chosen"] == "claude" and json.loads(row["candidates"])[0]["eligible"]
    assert Needs.model_validate_json(row["needs"]) == result.needs
    db.close()
