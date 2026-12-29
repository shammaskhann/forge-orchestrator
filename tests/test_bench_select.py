import pytest

from forge.bench_select import BROKEN, load_cases, main_report, run_selection_bench
from forge.config import Settings
from forge.registry import Registry


@pytest.fixture(scope="module")
def report():
    settings = Settings()
    return run_selection_bench(Registry.load(settings), load_cases(), settings.skill_budget_tokens)


def test_agents_and_required_skills(report):
    assert [(c.id, c.agent) for c in report.cases if c.agent != c.expected] == []
    assert [(c.id, c.missing) for c in report.cases if c.missing] == []
    assert report.recall == 1.0


def test_sends_less_than_every_skill(report):
    assert 0 < report.skill_tokens < report.all_skill_tokens
    assert report.prompt_tokens < report.all_prompt_tokens


def test_repeatable_and_quick(report):
    assert report.repeatable
    assert max(c.latency_ms for c in report.cases) < 200


def test_broken_definitions_are_reported(report):
    assert report.broken == {name: True for name in BROKEN}


def test_cases_must_require_only_relevant_skills(tmp_path):
    bad = tmp_path / "cases.yaml"
    bad.write_text(
        "cases:\n- {id: x, needs: [], writes: null, agent: cto, kind: plan, text: t, files: [], stack: [],\n"
        "   required: [global.debugging], relevant: []}\n"
    )
    with pytest.raises(ValueError, match="relevant"):
        load_cases(bad)


def test_report_text():
    text = main_report(Settings())
    assert "Required skill recall | 100%" in text
    assert "Registry.load" in text
