---
title: Runtime and IPC
reviewed: true
tags:
  - architecture
  - ipc
  - vscode
  - ollama
code_refs:
  - services/orchestrator/src/ipc/uds_server.py::JsonRpcUdsServer
  - apps/vscode-extension/src/webview/components/SettingsPanel.tsx::SettingsPanel
  - services/orchestrator/src/llm/model_specs.py::resolve_level
  - services/orchestrator/src/llm/provider.py::UniversalLLMProvider.generate
---

# Runtime and IPC

## Overview
The extension owns configuration; the orchestrator owns execution. `JsonRpcUdsServer` bridges them over a local socket. See `services/orchestrator/src/ipc/uds_server.py`.

## Key Design / Rules
- **Lossless config round-trip:** the settings panel must preserve unknown and hand-edited blocks (`compaction`, `experimental`, ...) on save. There is a regression test for exactly this; editing one LLM field must not drop the rest of the profile.
- **Panel location:** `apps/vscode-extension/src/webview/components/SettingsPanel.tsx` — note it lives under `src/webview/components/`.
- **Thinking-level resolution:** `resolve_level()` picks `step_override` over the configured level, strips/normalizes it, and logs the resolved value.
- **Silent-ignore hazard:** this Ollama build accepts an unknown `reasoning_effort` without error, so an unsupported level is logged at WARNING naming the levels the model actually advertises.
- **Local-only gating:** `generate()` must only inject `reasoning_effort` for a local Ollama endpoint (`_is_local_ollama`); Azure and generic OpenAI-compatible endpoints never receive it.

## Related
[[context-and-local-llm-pitfalls]], [[prompt-caching]], [[dual-store-memory]].
