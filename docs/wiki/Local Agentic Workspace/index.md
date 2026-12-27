# Local Agentic Workspace — Wiki Index

## Architecture
- [[context-engineering]] — Sliding window, stale observation trimming, truncation shield, pagination.
- [[prompt-caching]] — Layer 1–3 KV prefix ordering and finish_task decode-bottleneck rules.
- [[dual-store-memory]] — KùzuDB semantic graph + LanceDB episodic store (Verified Patterns / Known Pitfalls).
- [[rag-and-indexing]] — LanceDB + FastEmbed + bge-reranker, exclusion rules, hybrid lexical boost, path_prefix.
- [[runtime-and-ipc]] — VS Code extension, PyInstaller backend, TCP JSON-RPC, lossless SettingsPanel, Ollama thinking levels.
- [[workflows-and-skills]] — `warp/workflows/` JSON schema, phased constraints, and `SKILL.md` alignment.

## Decisions (ADRs)
- [[kuzudb-over-langgraph]] — Why embedded KùzuDB + manual `asyncio` beat LangGraph and daemon graph DBs.
- [[inline-stale-trimming]] — Why read-only v3 trimming in `build_safe_context` beat v1/v2 mutating trimmers.

## Pitfalls
- [[context-and-local-llm-pitfalls]] — Qwen4 thinking-token exhaustion, silent observation eviction, KùzuDB duplicate prefs, config overwrite bugs.

## Meta
- [[log]] — Append-only changelog of wiki updates.