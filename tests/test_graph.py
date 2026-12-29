import time

import pytest

from forge.graph import (
    Dependency,
    TaskGraph,
    TaskNode,
    TaskState,
    overlap,
    path_lengths,
    resolve,
    shared_files,
    validate_graph,
)
from forge.models import Condition, Risk, TaskStatus

S = TaskStatus


def deps(*names):
    """Dependencies; a name ending in "!" only needs the other task to have finished."""
    return [
        Dependency(
            task=n.rstrip("!"), condition=Condition.FINISHED if n.endswith("!") else Condition.SUCCEEDED
        )
        for n in names
    ]


def node(key, *needs, **fields):
    fields = {"title": key, "acceptance": ["works"], **fields}
    return TaskNode(key=key, depends_on=deps(*needs), **fields)


def check(*tasks, max_tasks=2000, max_depth=2000, **known):
    return validate_graph(TaskGraph(tasks=list(tasks)), max_tasks=max_tasks, max_depth=max_depth, **known)


def state(key, status=S.PENDING, *needs, held=False):
    return TaskState(key, status, deps(*needs), held)


def test_good_graph():
    tasks = [node("a"), node("b", "a"), node("c", "a!", "b"), node("r", "c", kind="review", acceptance=[])]
    assert check(*tasks, capabilities=[], agents=[]) == []


@pytest.mark.parametrize(
    ("tasks", "words"),
    [
        ([], "no tasks"),
        ([node("a"), node("a")], "'a' appears more than once"),
        ([node("", title="t")], "number 1 ('t') has an empty key"),
        ([node("a", title=" ")], "'a' has an empty title"),
        ([node("a", kind="dance")], "unknown kind 'dance'"),
        ([node("a", "x")], "'a' depends on unknown task 'x'"),
        ([node("a", "a")], "'a' depends on itself"),
        ([node("a"), node("b", "a", "a!")], "'b' lists the dependency 'a' twice"),
        ([node("a", "b"), node("b", "a")], "cycle: a -> b -> a"),
        ([node("x", "a"), node("a", "b"), node("b", "c"), node("c", "a")], "cycle: a -> b -> c -> a"),
        ([node("a", acceptance=[])], "'a' has no acceptance criteria"),
        ([node("a", capabilities=["fly"])], "unknown capability 'fly'"),
        ([node("a", agent="bob")], "unknown agent 'bob'"),
        ([node("a", writes="code", risk=Risk.HIGH)], "no approval reason"),
    ],
)
def test_one_fault(tasks, words):
    problems = check(*tasks, capabilities=["code"], agents=["amy"])
    assert len(problems) == 1
    assert words in problems[0]


def test_limits_and_unchecked_ids():
    chain = [node("a"), node("b", "a"), node("c", "b")]
    assert check(*chain, max_tasks=3, max_depth=3) == []
    too_many, too_deep = check(*chain, max_tasks=2, max_depth=2)
    assert "3 tasks" in too_many
    assert "'c'" in too_deep and "chain of 3" in too_deep
    assert check(node("a", agent="bob", capabilities=["fly"])) == []
    assert check(node("a", writes="code", risk=Risk.HIGH, approval="drops a table")) == []


def test_several_faults_at_once():
    problems = check(
        node("a", "b", "ghost", title=""),
        node("b", "a", "b", acceptance=[]),
        node("b", kind="nope"),
        node("", "a", "a!"),
        max_tasks=1,
        max_depth=1,
    )
    text = "\n".join(problems)
    for words in (
        "4 tasks",
        "unknown task 'ghost'",
        "empty title",
        "depends on itself",
        "no acceptance",
        "more than once",
        "unknown kind",
        "empty key",
        "twice",
        "cycle",
    ):
        assert words in text
    assert "chain of" not in text


def test_shared_files():
    def writer(key, *needs, files=("src/",), writes="code"):
        return node(key, *needs, files=list(files), writes=writes)

    graph = TaskGraph(
        tasks=[
            writer("a", files=["src/api/**"]),
            writer("b", files=["src/api/users.py"]),
            writer("mid", "a", files=[], writes=None),
            writer("after", "mid"),
            writer("tests", writes="tests"),
            writer("unknown", files=[]),
        ]
    )
    assert shared_files(graph) == [("a", "b"), ("b", "after")]
    assert check(*graph.tasks) == []
    assert shared_files(TaskGraph(tasks=[writer("a", "b"), writer("b", "a")])) == []


@pytest.mark.parametrize(
    ("condition", "before", "after"),
    [
        ("", S.SUCCEEDED, S.READY),
        ("", S.RUNNING, S.PENDING),
        ("", S.FAILED, S.BLOCKED),
        ("", S.CANCELLED, S.BLOCKED),
        ("", S.SKIPPED, S.BLOCKED),
        ("!", S.SUCCEEDED, S.READY),
        ("!", S.FAILED, S.READY),
        ("!", S.CANCELLED, S.READY),
        ("!", S.SKIPPED, S.READY),
        ("!", S.RUNNING, S.PENDING),
    ],
)
def test_conditions(condition, before, after):
    result = resolve([state("a", before), state("b", S.PENDING, "a" + condition)])
    assert list(result) == ["b"]
    assert result["b"].status == after


@pytest.mark.parametrize("step", [1, -1])
def test_blocking_spreads_and_lifts(step):
    def run(a, b_and_c):
        tasks = [
            state("a", a),
            state("b", b_and_c, "a"),
            state("c", b_and_c, "b"),
            state("d", S.PENDING, "b!"),
        ]
        return resolve(tasks[::step])

    result = run(S.FAILED, S.PENDING)
    assert result["b"].status == result["c"].status == S.BLOCKED
    assert "a, which is failed" in result["b"].reason
    assert "b, which is blocked" in result["c"].reason
    assert result["d"].status == S.PENDING  # it waits for b to finish, and blocked is not finished

    result = run(S.PENDING, S.BLOCKED)
    assert result["a"].status == S.READY
    assert result["b"].status == result["c"].status == S.PENDING
    assert result["c"].reason == "waits for b"


def test_held_missing_and_waiting():
    result = resolve(
        [
            state("h", S.READY, held=True),
            state("after", S.PENDING, "h"),
            state("lost", S.PENDING, "ghost!"),
            state("a", S.RUNNING),
            state("b", S.QUEUED),
            state("c", S.PENDING, "a", "b"),
        ]
    )
    assert result["h"].status == result["after"].status == result["lost"].status == S.BLOCKED
    assert "refused" in result["h"].reason
    assert "ghost" in result["lost"].reason
    assert result["c"].reason == "waits for a, b"
    assert set(result) == {"h", "after", "lost", "c"}


def test_path_lengths():
    tasks = [
        state("a"),
        state("b", S.PENDING, "a"),
        state("c", S.PENDING, "b"),
        state("d", S.PENDING, "a", "x"),
    ]
    assert path_lengths(tasks) == {"a": 3, "b": 2, "c": 1, "d": 1}
    assert path_lengths(tasks[::-1]) == path_lengths(tasks)
    looped = [state("a", S.PENDING, "b"), state("b", S.PENDING, "a")]
    assert set(path_lengths(looped)) == {"a", "b"}
    assert set(resolve(looped)) == {"a", "b"}


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("src/api/**", "src/api/users.py"),
        ("src/", "src/a.py"),
        ("src/api", "src/api/deep/users.py"),
        ("src/api", "src/**/*.py"),
        ("SRC\\Api\\Users.py", "./src/api/users.py"),
        ("*.md", "docs/readme.md"),
        ("*.md", "docs"),
        ("**/*.md", "README.md"),
        ("src/*/test_?.py", "src/api/*"),
        ("a*b", "*c*"),
        ("src/[ab].py", "src/a.py"),
        ("site.web", "site.web/index.html"),
        (".github", ".github/workflows/ci.yml"),
        (".", "anything.txt"),
    ],
)
def test_overlap(one, other):
    assert overlap([one], [other])
    assert overlap([other], [one])


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("src/api/**", "src/web/**"),
        ("src/a.py", "src/b.py"),
        ("a/*.py", "b/*.py"),
        ("*.css", "*.py"),
        ("src/api", "src/apis/x.py"),
        ("README.md", "*.py"),
        ("src/a?.py", "src/a.py"),
    ],
)
def test_no_overlap(one, other):
    assert not overlap([one], [other])
    assert not overlap([other], [one])


def test_overlap_lists():
    assert overlap([], ["a"]) and overlap(["a"], [])
    assert overlap(["x.py", "src/"], ["y.py", "src/z.py"])


def test_large_graphs_are_fast():
    nodes = [
        node(f"t{i}", *([f"t{i - 1}"] if i % 50 else []), writes="code", files=[f"src/m{i}/**"])
        for i in range(500)
    ]
    states = [state(f"t{i}", S.PENDING, *([f"t{i - 1}"] if i else [])) for i in range(3000)]
    started = time.perf_counter()
    assert check(*nodes) == []
    assert shared_files(TaskGraph(tasks=nodes)) == []
    assert path_lengths(states)["t0"] == 3000
    assert resolve([state("t0", S.FAILED), *states[1:]][::-1])["t2999"].status == S.BLOCKED
    assert (
        "chain of 3000"
        in check(
            *[node(s.key, *[d.task for d in s.depends_on]) for s in states], max_tasks=3000, max_depth=10
        )[-1]
    )
    assert time.perf_counter() - started < 10
