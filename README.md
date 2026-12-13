# onprem.ai Model benchmarks

Benchmarks of deploy profiles that run outside the [platform](https://github.com/onprem-ai/platform),
in two families:

- **Performance**: how fast a model serves on its GPUs (throughput, latency, capacity).
- **Accuracy**: how correctly a model does the work.

Every run generates result files in the format of the
[deployment-catalog](https://github.com/onprem-ai/deployment-catalog) specification
(`spec/schemas/ai-deploy-profiles/`), which go into the measured card's `benchmarks/` directory.
The platform reads and shows them; it does not run what is here.

| Directory | Family | What |
|---|---|---|
| `performance/` | performance | the load generator, its workloads, data sets and call presets (to come, see onprem-ai/platform#63) |
| `accuracy/` | accuracy | agentic benchmarks: a model works as an agent on public tasks, suites `coding` and `office` |
| `app/` | accuracy | bench-app: runs the accuracy index against any OpenAI-compatible API, with a dashboard and a live view of the agents |

A directory sorts runs, not single figures. The OCR and decision runs of the load generator also
give an accuracy figure, from the full pass after their levels: that figure belongs to the
performance run it comes from, so it lives under `performance/`.

Data sets live with what uses them; there is no top-level data set directory.
