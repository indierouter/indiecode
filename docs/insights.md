# Model selection, evaluations and project knowledge

## Model diagnostics

```sh
ic models health --json
ic models benchmark --samples 3
ic models compare @local:small @local:large --samples 2 --json
ic models stats
ic eval regression --list
ic eval coding --max-tokens 12000 --json
```

Health checks the selected model against the provider listing and reports the advertised context window and capabilities where supported. It samples NVIDIA utilization and memory if `nvidia-smi` is installed. An empty GPU list means no local sample was available. A provider without model listing support can still support inference. Explicit provider capabilities override detected values.

Benchmark and compare use a short arithmetic question. Reported throughput includes request latency. They send real requests and can incur charges. For a task-level comparison, use `ic eval coding|linux|devops|agents` with the desired `--model`. The regression suite combines all four. Each case requires a simulated inspection tool call and an objectively scored short answer. No generated code runs. The report includes completion rate, elapsed time and reported tokens per successful case including the cost of failures. A missed case returns exit 1. Results can vary by run and exact answer formatting. These small fixtures complement the integration suite.

Local model statistics accumulate in `$INDIECODE_HOME/inference.sqlite` by provider and model. They contain aggregate usage and timing data, without prompts or replies. The `priced` count indicates how many calls contributed an estimate. Set `INDIECODE_METRICS=0` to disable recording. Worker-mode requests use their own event streams.

Set optional routes in `$INDIECODE_HOME/models.json`. Explicit model, endpoint or provider flags override the main command route. Choose providers that may receive the project's context.

```json
{
  "plan": "@local:small",
  "review": "@local:large",
  "run": "@local:large",
  "compact": "@local:small",
  "subagent": "@local:small"
}
```

Use `--fallback-model @backup:coder` to authorize another provider to receive the conversation if a request fails with a transient error before a reply. The next normal request still uses the primary route. Omit this option to leave failover disabled. Tool batches limit subagent parallelism under high host load and serialize delegated model work when usage budgets are enabled. The harness keeps recent copies of duplicate tool outputs under context pressure.

## Structured knowledge

```sh
ic knowledge add --kind decision --source ADR-17 --days 90 "Deploy via the blue environment first"
ic knowledge search deploy --json
ic knowledge correct 1 "Deploy via the green environment first"
ic plan --recall "How should we deploy?"
ic knowledge forget 1
ic knowledge prune
```

Notes are stored under the resolved workspace path in `$INDIECODE_HOME/knowledge.sqlite`. Kinds include decision, convention, lesson, recipe and note. Corrections increment the revision. Expired notes are excluded from search and prune removes them. Search considers the latest 5,000 notes for that workspace. Relevance combines word overlap, freshness and optional vector similarity.

Recall is off by default. With `--recall`, the current request selects excerpts from up to four notes to include in the model context. This store is separate from the original Markdown memory files. Keep credentials out of notes.

For local semantic search set `INDIECODE_EMBEDDINGS_URL=http://127.0.0.1:8081/v1/embeddings` and `INDIECODE_EMBEDDINGS_MODEL` to a model served there. The endpoint receives note text on add or correction and query text on search or recall. Only numeric loopback HTTP addresses are accepted. Existing notes without a matching embedding remain searchable by word overlap.
