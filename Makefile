.PHONY: init test lint check smoke bench bench-p1 bench-p2 bench-p3 bench-p4 bench-p5 bench-public bench-public-precise bench-contextbench-spans bench-public-live bench-public-extra bench-public-rivals bench-router bench-router-rivals bench-all bench-offline validate-p3 submit-swebench-live submit-swebench-live-preflight submit-contextbench-agent dashboard readme web-sync web-build web-dev

UV ?= uv
MODE ?= --quick
SPLIT ?= dev

init:            ## install deps (+ Anthropic SDK executor, + bench baselines: jedi, fastembed)
	$(UV) sync --all-extras

test:            ## offline test-suite (no network, no keys)
	$(UV) run pytest -m "not live"

lint:
	$(UV) run ruff check .

smoke:           ## live SubQ smoke test (needs SUBQ_API_KEY)
	$(UV) run zerogrep smoke
	$(UV) run pytest -m live -p no:cacheprovider

bench-p1:        ## Pillar 1: diff-tail prefix-cache stability (MODE=--full for all 10 edits)
	$(UV) run python -m benchmarks.pillar1_diff_tail $(MODE) --resume

bench-p2:        ## Pillar 2: 20 held-out PR localization + abstention ablation
	$(UV) run python -m benchmarks.pillar2_pr_localization $(MODE) --resume

bench-p3:        ## Pillar 3: live coding agent, Arms A-E, pytest-verified
	$(UV) run python -m benchmarks.pillar3_live_agent $(MODE) --resume

bench-p4:        ## Pillar 4: wide changes in a repo the model has never seen (MCP Python SDK v2)
	$(UV) run python -m benchmarks.pillar4_fresh_repo $(MODE) --resume

bench-p5:        ## Pillar 5: sweep - apply one rule to every function of the never-seen repo (MODE=--quick: dev rules)
	$(UV) run python -m benchmarks.pillar5_sweep $(MODE) --resume

bench-public:    ## public benchmarks: SWE-bench Lite + ContextBench file localization (SPLIT=dev|test; see docs/PUBLIC_BENCHMARKS.md)
	$(UV) run python -m benchmarks.public_swebench_loc --split $(SPLIT)
	$(UV) run python -m benchmarks.public_contextbench --split $(SPLIT)

bench-router:    ## router benchmark: is each query sent to the tool that should answer it? (SPLIT=dev|test)
	$(UV) run python -m benchmarks.router_bench --split $(SPLIT)

bench-router-rivals:  ## four other routers (majority, keyword rules, Snap alone, Savant) on the router's 396 test queries
	$(UV) run python -m benchmarks.router_baselines

bench-public-precise: ## SWE-bench Lite + ContextBench with locate --precise (policies fixed on dev)
	$(UV) run python -m benchmarks.public_swebench_precise --split test --policy savant_first
	$(UV) run python -m benchmarks.public_contextbench_precise --split test --policy edit_context

bench-contextbench-spans: ## ContextBench Gate-1 span extraction + official EuniAI/ContextBench evaluator
	$(UV) run python -m benchmarks.public_contextbench_spans --split test --workers 8 --eval-official

bench-public-live: ## SWE-bench-Live (2024-2025 fresh issues) localization benchmark (BM25, locate, locate --precise)
	$(UV) run python -m benchmarks.public_swebench_live_loc --arms bm25,zerogrep_locate --workers 2
	$(UV) run python -m benchmarks.public_swebench_live_loc --arms zerogrep_precise --savant-workers 8

bench-public-extra: ## SWE-bench Pro hard, Loc-Bench V1 (+ --precise), SWE-bench Multilingual, LongBench v2 Code, SWE-Atlas QnA
	$(UV) run python -m benchmarks.public_swebench_pro_loc --precise --resume
	$(UV) run python -m benchmarks.public_locbench --arms bm25,zerogrep_locate --workers 2
	$(UV) run python -m benchmarks.public_locbench_precise --workers 6 --resume
	$(UV) run python -m benchmarks.public_swebench_multilingual --arms bm25,zerogrep_locate --workers 2
	$(UV) run python -m benchmarks.public_longbench_code --resume
	$(UV) run python -m benchmarks.public_swe_atlas_qna

bench-public-rivals: ## The FastAPI test's other setups on SWE-bench Live, Multilingual and Pro hard (about 2,850 Savant runs)
	$(UV) run python -m benchmarks.public_rivals
	$(UV) run python -m benchmarks.public_rivals --report

submit-swebench-live-preflight: ## Offline compliance + schema preflight for SWE-bench-Live/submission
	$(UV) run python scripts/run_swebench_live_submission.py --preflight
	$(UV) run python submissions/contextbench/run_full_agent.py --preflight

submit-swebench-live: ## Run Docker-based SWE-bench-Live/submission rollout + official evaluation
	$(UV) run python scripts/run_swebench_live_submission.py --split lite --workers 4 --run-eval

submit-contextbench-agent: ## Run Docker-based ContextBench full agent (mini-swe-agent + ZeroGrep) + official eval
	$(UV) run python submissions/contextbench/run_full_agent.py --bench Verified,Pro,Poly,Multi --workers 4 --eval

validate-p3:     ## rebuild + verify the Pillar 3 task set (offline, runs fastapi tests)
	$(UV) run python -m benchmarks.pillar3_live_agent --validate --offline

bench: bench-all ## alias for bench-all

bench-all:       ## everything, in order, then dashboard + README tables
	$(UV) run python -m benchmarks.run_all $(MODE) --resume

bench-offline:   ## no API calls: local measurements + dataset/task validation only
	$(UV) run python -m benchmarks.run_all --full --offline

dashboard:       ## results/*.json -> docs/index.html, and refresh README/launch-post tables
	$(UV) run python dashboard/build_dashboard.py --repo-url "$(or $(REPO_URL),https://github.com/yigitkucuk/zerogrep)"
	$(UV) run python scripts/render_readme_tables.py

readme:
	$(UV) run python scripts/render_readme_tables.py

web-sync:        ## sync results/*.json -> web/src/data/{benchmarks,traces}.json + public/llms*.txt
	cd web && npm run sync-data

web-build:       ## syntax-check, sync, and build the zero-dependency static site in web/dist
	cd web && npm run check && npm run build

web-dev:         ## build and serve the static site locally on http://127.0.0.1:5199
	cd web && npm run dev

check: lint test web-build  ## full offline verification: lint + pytest + web syntax check & build
