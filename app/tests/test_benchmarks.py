"""Agent configurations as harbor serve receives them."""
from bench_app.benchmarks import ModelSettings, agent_config


def test_mini_swe_agent_gets_objects_not_json_text():
    # harbor serve validates kwargs as sent: litellm_model_registry is dict[str, Any] there (a string is refused
    # with "Input should be a valid dictionary"); only the CLI's --ak parses JSON text first.
    model = ModelSettings(base_url="http://gw/v1", model_id="org/m", temperature=0.6, top_p=0.95,
                          reasoning_effort="high", context_tokens=131072)
    config = agent_config("mini-swe-agent", model, "sk")
    kwargs = config["kwargs"]
    assert kwargs["litellm_model_registry"]["openai/org/m"]["max_input_tokens"] == 131072
    assert kwargs["config"] == {"model": {"model_kwargs": {"temperature": 0.6, "top_p": 0.95}}}
    assert kwargs["reasoning_effort"] == "high"


def test_aider_gets_the_model_sampling_and_an_output_limit():
    # Without extra_params Aider sends temperature 0 and no limit: Qwen looped for 25 minutes in a test run.
    model = ModelSettings(base_url="http://gw/v1", model_id="org/m", temperature=1.0, top_p=0.95,
                          reasoning_effort="high", context_tokens=131072)
    params = agent_config("aider", model, "sk")["kwargs"]["extra_params"]
    assert params == {"max_tokens": 32768, "temperature": 1.0, "top_p": 0.95,
                      "extra_body": {"reasoning_effort": "high"}}
