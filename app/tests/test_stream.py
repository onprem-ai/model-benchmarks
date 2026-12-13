"""Live view helpers."""
from bench_app.stream import _summary, compose_project


def test_compose_project_follows_harbor_naming():
    # Harbor names the trial's compose project after f"{trial}__env", lowercased (docker compose rule).
    assert compose_project("1-1_3__AMAcJUG") == "1-1_3__amacjug__env"
    assert compose_project("_x.y__Ab") == "0_x-y__ab__env"


def test_trajectory_summary_reads_the_last_step():
    text = ('{"steps": [{"step_id": 1, "message": "x"}, {"step_id": 2, "source": "agent", '
            '"message": "```json\\n{\\"analysis\\": \\"look at a.xlsx\\"}\\n```"}]}')
    assert _summary(text) == {"step": 2, "source": "agent", "summary": "look at a.xlsx"}
    assert _summary("not json") is None and _summary('{"steps": []}') is None
