# onprem.ai Model benchmarks

Measurements of deploy profiles that run outside the [platform](https://github.com/onprem-ai/platform): what a deployed model gets right
(agentic bundles) and, later, the load workloads. Every run generates result files in the format of the
[deployment-catalog](https://github.com/onprem-ai/deployment-catalog) specification
(`spec/schemas/ai-deploy-profiles/`), which go into the measured card's `benchmarks/` directory.

Nothing here ships with the platform or the catalog: it runs on a harness host of our own, against an
OpenAI-compatible endpoint (the platform's API gateway).

| Directory | What |
|---|---|
| `agentic/` | Agentic accuracy bundles: Harbor tasks, task lists, the result file writer |

The platform shows the result files (its control plane reads them); the catalog keeps them with the
card's journal. This repository holds only what produces them.
