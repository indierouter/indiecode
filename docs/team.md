# Team workflows

`ic team` runs a plan, implementation, review, and verification against the current Git commit. Implementation takes place in a detached worktree in the team's private Git repository. Review receives the implementation handoff and a patch excerpt. Verification checks the assembled patches with `git diff --check` and runs an operator-supplied command when provided.

```sh
ic team "Add pagination to the inventory endpoint" --verify "python -m unittest"
ic team --plan "Design pagination for the inventory endpoint"
ic team --manifest team.json --prompt-file objective.md --jobs 3
```

Team work starts at the repository root. It uses the commit captured at launch. Local staged, unstaged, ignored, and untracked files are outside that snapshot. The runner stores each implementation patch under the run's `patches/` directory and writes `team.patch` after successful integration. Inspect the patch before applying it to a checkout. Each verification task sees the patches in its own dependency graph, so include all implementation tasks in the final verifier's dependency chain when the command must verify the complete patch.

## Task manifests

Each task requires a unique `id` and one of the roles `plan`, `implement`, `review`, or `verify`. Use `depends_on` to list prerequisite task IDs. Optional `prompt`, `provider`, and `model` fields override or augment the invocation for that task. A `verify` task may specify a shell `command` to run after the Git patch check. Tasks with no outstanding prerequisites can run concurrently.

```json
{
  "tasks": [
    {"id": "plan", "role": "plan"},
    {"id": "api", "role": "implement", "depends_on": ["plan"], "prompt": "Implement the endpoint."},
    {"id": "tests", "role": "implement", "depends_on": ["plan"], "prompt": "Add endpoint tests."},
    {"id": "review", "role": "review", "depends_on": ["api", "tests"]},
    {"id": "verify", "role": "verify", "depends_on": ["review"], "command": "python -m unittest"}
  ]
}
```

Each dependent task receives its prerequisites' reports and works with all transitive implementation patches. Git performs three-way patch application. A conflicting join stops the affected task and blocks its dependents. The final integration also detects conflicts between independent tasks. Individual patches remain available for inspection. Review findings are advisory. Verification failures fail the workflow.

## Run controls

```sh
ic agents status RUN_ID
ic agents logs RUN_ID --task implement --tail 50
ic agents pause RUN_ID
ic agents resume RUN_ID
```

Omit the ID to select the most recently updated run. Add `--json` for machine-readable output. Team runs store task state, attempts, sessions, logs, and patches under `INDIECODE_HOME/teams/RUN_ID`. The home directory must be outside the source repository. The team controller runs in the foreground. Pause waits for in-flight attempts to finish and stops dispatching new work. Resume continues pending tasks using the saved commit, manifest, and completed handoffs.

Use `--jobs` to limit concurrency, `--timeout` for the attempt deadline, `--retries` to limit fresh attempts after failure, and `--max-rounds` to limit tool rounds. `--max-attempts` and `--budget-seconds` cap attempts and active time across the run. Time spent paused is excluded. Git setup and cleanup can extend elapsed time past a deadline.

## Permissions and providers

Plan and review are read-only. The default workflow in plan mode runs only its planner. Custom plan-mode workflows can use read-only roles and the built-in Git verification. Workers enforce the harness's deny rules and run without plugins, MCP, or shell hooks. Team subprocesses reuse the configured providers and accept `--provider`, `--model`, `--base-url`, `--effort`, and `--codemode`. Provide API credentials through the normal provider configuration or environment.

Treat implementation and shell verification as local execution with your account's privileges. Git worktrees isolate concurrent changes. Use a trusted repository, prompts, and verification commands.

### Agent limits and reassignment

Use `--max-tokens` and `--max-cost-usd` to set reported usage ceilings per agent attempt. Individual manifest entries can lower those limits through `max_tokens` and `max_cost_usd`. The fields `max_rounds` and `timeout` lower round and runtime limits. `tools` limits an agent to an explicit list such as `["read", "search", "repo"]`. These limits combine with normal permission checks. Cost budgets require configured pricing, and a completed request can exceed the limit.

For a paused or failed run, use `ic agents reassign RUN_ID --task api --model @local:coder`, then `ic agents resume RUN_ID`. Reassignment preserves completed tasks and the original run budget. It requires a pending or failed model task and remaining attempts.
