# Repository Agent Instructions

- Before building or changing UI in `web/src/`, read `web/src/DESIGN.md`, `web/src/tokens.css`, and `web/src/system.css`.
- Follow the design-engineering skills installed in `.agents/skills/` (notably `emil-design-eng`, `animate`, `choreograph`, `animation-performance`, `fix-layout-shift`, `better-typography`, `better-colors`, `better-layout`, `better-motion`, `better-ui`, `better-writing`).
- Do not overwrite `docs/` from `web/` unless explicitly requested.
- `web/` is the primary static site (zero npm dependencies, built by `cd web && npm run build` into `web/dist/`). When benchmark JSON files change under `results/` or `web/data/`, run `make web-build` (or `cd web && npm run build`) to refresh `web/src/data/`, `web/public/llms*.txt`, and `web/dist/`.
