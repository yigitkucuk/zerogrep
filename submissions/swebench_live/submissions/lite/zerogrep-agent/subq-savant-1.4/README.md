# ZeroGrep Agent (`subq-savant-1.4` + `subq-snap-1.3`) — SWE-bench-Live (lite)

- **Agent:** `zerogrep-agent` (ZeroGrep v0.2 Two-Model Repo Memory + ReAct executor)
- **Backbone Models:** SubQ Savant 1.4 (`subq-savant-1.4`, Repo RAM + `--precise` rerank + `surgical_brief` + `check_invariants` + `verify_change`) & SubQ Snap 1.3 (`subq-snap-1.3`, Gate 0 routing + cold-repo triage + Gate 2 adjudication)
- **Dataset:** `SWE-bench-Live/SWE-bench-Live` (`split=lite`)
- **Rollout Mode:** Single rollout per instance, strictly inside official `starryzhang` Docker containers

## Protocol Compliance Checklist

- [x] Single rollout per instance (no best-of-N selection or hidden test retries).
- [x] Strictly receives ONLY `problem_statement` and the `/testbed` container at `base_commit`.
- [x] Zero access to `hints_text`, `all_hints_text`, `FAIL_TO_PASS`, `PASS_TO_PASS`, `test_patch`, `patch`, or future commits.
- [ ] Full turn-by-turn trajectories stored under `trajs/<instance_id>.traj.json` _(pending Docker rollout)_.
- [ ] Evaluated with official `swebench.harness.run_evaluation --dataset_name SWE-bench-Live/SWE-bench-Live --split lite --namespace starryzhang` _(pending Docker rollout)_.

## Reproduction Commands

```bash
# 1. Run agent rollouts across all 300 SWE-bench-Live (lite) instances on a Docker host
export SUBQ_API_KEY=...
uv run python scripts/run_swebench_live_submission.py --split lite --workers 4

# 2. Run official SWE-bench-Live Docker harness evaluation
python -m swebench.harness.run_evaluation \
  --dataset_name SWE-bench-Live/SWE-bench-Live \
  --split lite \
  --namespace starryzhang \
  --predictions_path submissions/swebench_live/submissions/lite/zerogrep-agent/subq-savant-1.4/preds.json \
  --max_workers 4 \
  --run_id zerogrep_savant14_lite
```
