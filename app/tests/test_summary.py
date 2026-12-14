from bench_app.service import approach_digest


def _step(i, text="x" * 100):
    return {"step_id": i, "source": "agent", "message": f"note {i} {text}",
            "tool_calls": [{"function_name": "bash_command", "arguments": {"keystrokes": f"ls {i}\\n"}}],
            "observation": {"results": [{"content": f"out {i}"}]}}


def test_digest_holds_the_task_and_every_step_when_they_fit():
    text, used = approach_digest("Find the clause.", [{"step_id": 0, "source": "system", "message": "prompt"}, _step(1), _step(2)])
    assert used == 2 and "Find the clause." in text and "prompt" not in text
    assert "## Step 1 (agent)" in text and "$ ls 1" in text and "-> out 2" in text


def test_digest_keeps_the_first_steps_and_the_latest_when_cut():
    steps = [_step(i, "y" * 600) for i in range(1, 101)]
    text, used = approach_digest(None, steps, budget=8000)
    assert len(text) <= 8000 and 3 < used < 100
    assert "## Step 1 " in text and "## Step 3 " in text and "## Step 100 " in text and "## Step 4 " not in text
    assert f"(... {100 - used} steps left out ...)" in text and "(instruction not found)" in text
