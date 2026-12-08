# Agentic accuracy bundles

What a deployed model gets right when it works as an agent with the files and tools a task gives it,
measured with public benchmarks run by [Harbor](https://github.com/harbor-framework/harbor). Each task
runs in a container of its own; the model is reached only through the platform's API gateway; every
benchmark of a run writes one result file against the catalog specification's
`agentic-benchmark.schema.json` (`suite: coding` or `suite: office`).

| Bundle | Where | State |
|---|---|---|
| office | [`office/`](office/) | task sets prepared; the first runs are next |
| coding | the platform repository, `dev/agentic-benchmarks/` | runs; moves here after the office bundle runs |

The control plane shows, per suite, the newest result of each benchmark, from whichever run it came:
each benchmark can run and write its file on its own.
