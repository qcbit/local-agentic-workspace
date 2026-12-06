# Local Agentic Workspace

## Description

A powerful, privacy-first VS Code extension that integrates an autonomous, self-correcting AI agent directly into your local development environment. Built for speed and security, this extension relies entirely on local compute or cloud APIs, utilizing a Python-based orchestrator, TCP sockets for low-latency IPC, and flexible LLM providers.

## 🚀 Features

* **Autonomous Agent Loop**: A fault-tolerant, self-correcting AI agent capable of reasoning through codebase issues, patching code, and handling its own formatting or tool-call errors on the fly.
* **Proactive Error Interception**: Automatically monitors the VS Code integrated terminal. If a command fails (e.g., non-zero exit code), the agent intercepts the error output and proposes a fix.
* **Lightning-Fast IPC**: Utilizes JSON-RPC 2.0 over a local TCP socket (`127.0.0.1:7777`) for seamless communication between the VS Code extension host and the Python orchestrator.
* **Semantic Search & RAG**: Real-time file syncing and codebase indexing powered by a local LanceDB vector store for sub-100ms semantic search.
* **Interactive CodeLens Approvals**: AI-proposed file modifications are routed to a native VS Code Diff View, allowing the developer to review, approve, or reject changes via CodeLens before anything is written to disk.
* **Dynamic Workspace Profiles**: A React-based webview for real-time configuration syncing, allowing seamless swapping between different environment configurations, context windows, and model backends (such as Ollama or Google Gemini).

## 🏗️ Architecture

This project utilizes a dual-stack architecture to separate the editor UI from the heavy AI orchestration:

* **Frontend (VS Code Extension)**: Written in TypeScript and Node.js. Manages the UI, webviews (React), text document syncing, and the Warp Proxy Server.
* **Backend (Orchestrator)**: Written in Python. Hosts the Agent Loop, LanceDB vector store, and the Tool Registry.
* **Inference Engine**: Supports local execution via Ollama or high-capacity cloud endpoints like Google Gemini.

## 📋 Prerequisites

Before running the extension in development mode, ensure you have the following installed:

* VS Code (latest version)
* Node.js (v18+)
* Python (3.10+)
* Make (for build scripts)
* Ollama running locally (if using local models).

## 🛠️ Development Setup

### 1. Prepare the Local LLM (Optional)

If using local execution, ensure Ollama is running and pull your preferred models. Qwen3.8 is shown to have very good reasoning and coding ability.

```bash
ollama run qwen3.8:latest
```

### 2. Start Development Watchers

Open the repository root in your terminal and run the unified make command to install dependencies and start the TypeScript/React background watchers.

```bash
make dev
```

### 3. Launch the Extension

With `make dev` running in the background, open the repository in VS Code and press **Ctrl+F5**. The extension will automatically detect Development Mode and launch the Python orchestrator daemon on `127.0.0.1:7777`.

## ⚙️ Configuration & Multiple Profiles

The extension maintains its state in a `.agentic_config.json` file, which can exist at the workspace root or globally at `~/.agentic_config.json`. You can create, manage, and toggle between multiple named profiles to separate your local Ollama setup from enterprise cloud endpoints or Google Gemini.

### Managing Profiles via the UI

1. Click the Agentic Workspace item in the VS Code Status Bar (bottom right) to open the React Settings Panel.
2. Use the **Active Profile** dropdown to switch between existing configurations.
3. Type a name into the **New Profile name...** field and click **Add Profile** to create a fresh workspace profile.
4. Modify the profile parameters and click **Save & Sync to Orchestrator**.

---

### Setting Up a Google Gemini Profile

To configure a profile that uses Google's high-capacity Gemini models via OpenAI-compatible endpoints:

#### Step 1: Obtain a Google Gemini API Key

1. Navigate to **[Google AI Studio](https://aistudio.google.com/)** and sign in with your Google account.
2. Click on **Get API Key** in the left-hand sidebar.
3. Click **Create API Key** (you can create it for a new or existing Google Cloud project).
4. Copy the generated API key securely.

#### Step 2: Configure the Profile in VS Code

1. Open the Agentic Workspace Settings panel via the Status Bar.
2. Create a new profile named `Gemini` (or select an existing one) and configure the fields as follows:
* **Endpoint URL**: `https://generativelanguage.googleapis.com/v1beta/openai/`
* **API Key / Auth Token**: Paste your Google AI Studio API key.
* **Model Deployment Name**: Enter a supported model identifier, such as `gemini-2.5-pro` or `gemini-3.7-flash`.
* **Max Context Tokens**: Set up to `1048576` to leverage Gemini's 1-million-token input capacity.


3. Click **Save & Sync to Orchestrator**.

---

**Endpoint URL Tips:**

* **Ollama Native:** If using Ollama, ensure your endpoint points to the chat completions path: `http://127.0.0.1:11434/v1/chat/completions`. The orchestrator will automatically attempt to append this if you only provide the base port.
* **Google Gemini:** Use the OpenAI compatibility base URL: `https://generativelanguage.googleapis.com/v1beta/openai/`.
* **Azure/Enterprise Proxy:** If routing through an enterprise proxy, use the full deployment URL and ensure the API key is configured correctly in your profile settings.

## 🧠 Recommended Local Models

When configuring your memory or token limits for local models, refer to this table to ensure you give the agent enough room to read files without triggering context amnesia.

| Model (Ollama Tag) | Parameters | Native Context Window | Recommended `maxTokens` Setting |
| --- | --- | --- | --- |
| `qwen3.8:latest` | 27.3B | 262,144 | 65536 |
| `qwen4-35b-a3b:ud-iq4_xs` | 35B (3B active, MoE) | 1,048,576 | 65536 |

*(Note: Cloud models like Google Gemini support context windows up to 1,048,576 tokens).*

### Why the Recommended Setting Is Far Below the Native Context Window

The **Native Context Window** column is what the model was trained for, not what your machine can hold. Ollama must load the full set of weights *plus* a KV cache that grows linearly with context, and any overshoot is a hard failure (`model requires ... but only ... are available`), not a slowdown. The recommended values above are sized for a **32 GB Apple Silicon Mac**, where Ollama can realistically claim ~24.5 GiB after macOS reserves its own memory.

* **`qwen3.8:latest` (27.3B hybrid):** roughly **17.9 GiB** of weights in the default `Q4_K_M` build, including a 460.73M-parameter CLIP projector for vision and ~**64 KiB of KV cache per token**, because only 16 of its 64 layers use full attention. That leaves ~5.1 GiB for context — a ceiling of ~83,000 tokens. `65536` sits at ~23.4 GiB with ~1.1 GiB spare; the previous `128000` value projected to ~27.2 GiB and would **not** load on a 32 GB machine. Drop to `32768` if the host begins swapping.
* **`qwen4-35b-a3b:ud-iq4_xs` (35B MoE hybrid):** a larger model, but a cheaper one per token. Only 10 of its 40 layers use full attention, so the KV cache is just ~**20 KiB per token** — about **3.2x cheaper** than `qwen3.8`. The ~18.3 GiB of IQ4_XS weights dominate instead, which still affords `65536` at ~21.1 GiB. See the [32 GB Apple Silicon breakdown](#recommended-max-context-tokens-for-a-32-gb-apple-silicon-mac) below.

Both models are **hybrid** architectures, which is why they tolerate far more context than a dense model of similar size: `qwen3.8` devotes only 16 of 64 layers and `qwen4` only 10 of 40 layers to full attention, while the remainder use Gated DeltaNet linear attention whose state does not grow with context.

> **Sources:** The `qwen3.8:latest` figures come from its published `config.json` (64 layers, 4 KV heads, `head_dim` 256, `full_attention_interval` 4, `max_position_embeddings` 262144) and the [Unsloth model documentation](https://unsloth.ai/docs/models/qwen3.8). The `qwen4` figures come from its own `config.json` and [Unsloth documentation](https://unsloth.ai/docs/models/qwen4).
>
> `ollama show qwen3.8:latest` confirms the parameter count (27.3B), native context (262,144), quantization (`Q4_K_M`), and `vision` / `tools` / `thinking` capabilities. It does **not** report layer count, KV head count, or `head_dim`, so the 64 KiB-per-token geometry above remains derived from `config.json` rather than measured on your machine.
>
> If you pulled a different build, run `ollama list` to check the actual on-disk size and lower `maxTokens` if it exceeds the budget implied above — a heavier quant leaves less room for the KV cache. `65536` was verified to fit with at least 1 GiB spare across every plausible weight footprint for this model, from ~15.2 GiB up to ~17.9 GiB.

## 🤗 Importing Models from Hugging Face (Non-Ollama Models)

Not every model you want to run is published on the Ollama registry. Large GGUF quants such as the **Qwen4 35B-A3B UD-IQ4_XS** build are often distributed only through Hugging Face. You can pull these directly with the Hugging Face CLI and register them locally with Ollama, which makes them indistinguishable from any other model the orchestrator can call.

### Step 1: Install the Hugging Face CLI

```bash
pip install -U huggingface_hub
```

### Step 2: Move into the Ollama Home Directory

```bash
cd ~/.ollama
```

### Step 3: Download the GGUF Quant

Fetch only the quant folder you need so you do not pull the full multi-gigabyte repository.

```bash
hf download unsloth/Qwen4-35B-A3B-GGUF \
  --include "UD-IQ4_XS/*.gguf" \
  --local-dir ./qwen4-gguf
```

### Step 4: Register the Model with Ollama

Move into the downloaded quant directory and create a local model name for it.

```bash
cd qwen4-gguf/UD-IQ4_XS
```

If the repository ships a `Modelfile`, create the model directly from the directory:

```bash
ollama create qwen4-35b-a3b:ud-iq4_xs -f ./Modelfile
```

If no `Modelfile` is present, write one that points at the downloaded GGUF shard(s) and then create the model:

```Modelfile
FROM ./Qwen4-35B-A3B-UD-IQ4_XS.gguf
PARAMETER num_ctx 65536
```

```bash
ollama create qwen4-35b-a3b:ud-iq4_xs -f ./Modelfile
```

### Step 5: Verify the Model Runs

```bash
ollama run qwen4-35b-a3b:ud-iq4_xs
```

### Step 6: Confirm It Is Exposed by the Local Ollama API

```bash
curl -s http://localhost:11434/api/tags | grep qwen4-35b-a3b
```

If the model does not appear here, the orchestrator will not be able to deploy it — re-run Step 4 and check for errors.

### Step 7: Configure the Agentic Workspace Profile

1. Click the **Agentic Workspace** item in the VS Code Status Bar to open the Settings panel.
2. Change the **Local Models Path** to:
   * `~/.ollama/models/manifests-v2/ollama.com/library`
3. Enter `qwen4-35b-a3b:ud-iq4_xs` as the **Model Deployment Name**.
4. Enter `65536` as **Max Context Tokens**.
5. Click **Save & Sync to Orchestrator**.

### Recommended `Max Context Tokens` for a 32 GB Apple Silicon Mac

Qwen4-35B-A3B is a **hybrid** model: only 10 of its 40 layers use full GQA attention, while the other 30 are Gated-DeltaNet layers whose state stays fixed-size. That keeps the KV cache at roughly **20 KiB per token** (2 KV heads x 256 head dim x 10 full-attention layers x fp16), so context length is rarely the limiting factor — the **~18.3 GiB** of IQ4_XS weights is. On a 32 GB M1 Max that leaves about **4.7 GiB** for the KV cache once you reserve ~1.5 GiB for macOS and Metal command buffers.

| `Max Context Tokens` | KV cache | Total footprint | Verdict on 32 GB |
| -------------------- | -------- | --------------- | ---------------- |
| `32768`              | 0.6 GiB  | ~20.5 GiB       | Comfortable      |
| `65536`              | 1.3 GiB  | ~21.1 GiB       | **Recommended**  |
| `131072`             | 2.5 GiB  | ~22.3 GiB       | Fits, but tight  |
| `250000`             | 5.0 GiB  | ~24.8 GiB       | OOM              |
| `1048576`            | 20.0 GiB | ~39.8 GiB       | OOM              |

> **Warning:** Ignore the model's advertised 1M-token native context. Anything above `131072` exceeds the ~24.5 GiB Ollama can actually claim on this machine and fails with `model requires ... but only ... are available`. **65536** is the safest daily driver for an agentic workload; drop to `32768` if the host begins swapping.

## Minimum Hardware Requirements

Because the extension supports two primary operational profiles—Local Daemon + Cloud Endpoint versus Full Local Inference—the hardware requirements diverge based on where the LLM runs.

**Profile 1: Local Daemon + Cloud API (Gemini / Azure / Hosted Endpoint)**

In this mode, your machine only runs the VS Code extension, the Python orchestrator daemon, LanceDB, and the local ONNX embedding/reranking models (all-MiniLM-L6-v2 and bge-reranker-v2-m3).   

|Component| Minimum Specification | Recommended Specification|
|--|--|--|
|CPU|Quad-core 64-bit (Intel 8th Gen+ / AMD Ryzen 2000+ with AVX2, or Apple Silicon M1)	|8-core CPU (Apple Silicon M-series or modern AMD/Intel)|
|RAM	|8 GB (System total: ~1.5–2 GB consumed by extension, Python daemon, and ONNX models)	|16 GB|
|Disk Storage	|2.5 GB free space (Extension, PyInstaller binary, LanceDB storage, and ~/.cache/fastembed weights)	|10 GB+ SSD (for large LanceDB codebase indexes)|
|Supported OS	|macOS 12+ (arm64 / x64), Ubuntu 20.04+ / Debian 11+ (x64), Windows 10/11 (x64)	|macOS 14+ (arm64), Windows 11, Ubuntu 22.04+|

**Profile 2: Full Local Inference (Orchestrator + Local Model)**

|Component| Minimum Specification | Recommended Specification |
|--|--|--|
|Apple Silicon (macOS)|	M1 / M2 with 16 GB Unified Memory (Runs 8B Q4 at ~25–35 tok/s)|	M2 Pro / M3 Pro+ with 24 GB+ Unified Memory|
|Windows / Linux (GPU)|	4-core CPU + NVIDIA GPU with 8 GB VRAM (RTX 3060/4060)|	8-core CPU + NVIDIA GPU with 12 GB–16 GB VRAM|
|Windows / Linux (CPU-only)	|8-core modern CPU + 16 GB DDR4/DDR5 RAM (~6–12 tok/s inference)	|12-core+ CPU with high-speed DDR5 RAM|
|Disk Storage	|10 GB free space (Accommodates the ~5 GB Ollama model blob plus ONNX/LanceDB data)|	25 GB+ NVMe SSD|

## RAG Reranking

The reranker automatically detects system hardware (Apple Silicon, CPU core count, and RAM) to adjust the candidate_pool_k dynamically, preventing latency spikes on lower-end machines.

**Reranking Configuration**:

To customize or disable the reranker, update your .agentic_config.json profile:

```JSON
"rag": {
  "rerank": {
    "enabled": true,
    "model": "BAAI/bge-reranker-base",
    "top_k": 5,
    "candidate_pool_k": "auto",
    "max_latency_ms": 250,
    "fallback_to_distance": true
  }
}
```

## 🚑 Troubleshooting

* **Context Limit Reached (Amnesia Loop):** If the agent repeatedly loops on a task and the logs show `Summarizing and dropping old messages...`, the agent's memory is full. Increase your `maxTokens` limit in the settings to accommodate larger files.
* **Blank Chat Webview:** If the React chat panel loads entirely white, the VS Code state cache may be poisoned. Run `make dev` to ensure the webview bundle is compiled, then run the `Developer: Reload Window` command in VS Code.
* **Port 7777 in Use:** If the backend fails to spawn, a previous orphaned Python process may be holding the TCP socket open. Terminate the process manually using `lsof -i :7777` and `kill -9 <PID>`.
* **SQLite**:
  * Run ```sqlite3 .agentic_workspace/db/orchestrator.db```
```SQL
.mode column
.header on
```
  * View All Sessions and Message Counts
```SQL
SELECT session_id, count(*) as message_count, max(created_at) as last_active 
FROM messages 
GROUP BY session_id 
ORDER BY last_active DESC;
```

## 🛡️ Privacy & Security

This extension is designed to be customizable and secure.

* **No Telemetry**: No data is sent to external servers when using local models.
* **Local Vector DB**: LanceDB runs strictly on the host machine.
* **Explicit Approvals**: The agent cannot write to the file system without explicit user approval via the CodeLens diff UI.
