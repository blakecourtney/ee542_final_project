# Fitness AI Coaching System

This project combines Garmin workout and recovery data, deterministic training
analytics, retrieved fitness knowledge, and an optional local LLM into
Streamlit coaching interfaces.

The repository contains:

- `code/garmin-ingest/app.py` - trainer-facing coaching portal.
- `code/garmin-ingest/garmin_ingest/` - Garmin API ingestion, SQLite storage,
  analytics context, and sync tools.
- `fitness_rag_starter/app.py` - standalone athlete-facing Streamlit RAG
  coach.
- `fitness_rag_starter/rag/` - knowledge-base indexing and retrieval scripts.
- `fitness_rag_starter/knowledge_base/` - source documents and processed
  knowledge used to build the FAISS index.
- `AI_INFERENCE_DESIGN.md` - system architecture and project design notes.

## Requirements

- Python 3.12 or newer
- macOS, Linux, or Windows
- An optional Garmin Personal API key
- An optional local OpenAI-compatible LLM server

Python dependencies are collected in `requirements.txt`.

## Quick start

From the repository root:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

On Windows, activate the environment with:

```powershell
.venv\Scripts\Activate.ps1
```

The repository already includes a Garmin database and a built RAG index in
many of the demo directories. You can therefore use the bundled/demo data
before configuring Garmin or downloading a model.

## Run the main trainer portal

```bash
cd code/garmin-ingest
streamlit run app.py
```

Open the local URL printed by Streamlit, normally
`http://localhost:8501`.

The portal provides:

- a Garmin activity and recovery dashboard;
- workout-specific analytics and rule-based feedback drafts;
- athlete selection and trainer editing;
- approved-feedback storage for future coaching corrections;
- optional rewriting of drafts in a configured coach persona.

When a local LLM is unavailable, the portal continues to generate its
deterministic analytics-based drafts.

## Run the standalone RAG coach

```bash
cd fitness_rag_starter
streamlit run app.py
```

Open `http://localhost:8501`. This interface reads the built FAISS index from
`fitness_rag_starter/index_v2/` and structured Garmin context when available.

The command-line RAG demo is also available:

```bash
cd fitness_rag_starter
python chatbot.py
```

## Add Garmin data

1. Create a Personal API key in your Garmin Connect account settings.
2. From the repository root, create `.env`:

   ```dotenv
   GARMIN_PERSONAL_API_KEY=your-key-here
   ```

3. Install project dependencies and sync from the Garmin application directory:

   ```bash
   cd code/garmin-ingest
   python -m garmin_ingest.sync
   ```

The normal sync downloads new activities and refreshes recent daily health
data. A full recheck is available with:

```bash
python -m garmin_ingest.sync --full
```

Use `--full` after changing or renaming older activities in Garmin. Do not
commit `.env` or the SQLite database.

Data is stored by default in:

```text
code/garmin-ingest/data/garmin.db
```

You can inspect a standalone analytics demo without connecting to Garmin:

```bash
cd code/garmin-ingest
python demo.py --sample
python demo.py --db data/garmin.db --goal endurance
```

## Start the optional local LLM

The Streamlit and RAG applications expect an OpenAI-compatible chat endpoint
at:

```text
http://127.0.0.1:8001/v1
```

Start your local `llama.cpp`, compatible llama-server, or other
OpenAI-compatible server with a fitness-suitable instruction model and expose
the chat-completions and models endpoints on port 8001. If the server uses a
different address or model, set environment variables before starting Streamlit:

```bash
export LLM_API_BASE=http://127.0.0.1:8001/v1
export LLM_MODEL=your-loaded-model-id
```

On Windows PowerShell:

```powershell
$env:LLM_API_BASE="http://127.0.0.1:8001/v1"
$env:LLM_MODEL="your-loaded-model-id"
```

The applications can also run without `LLM_MODEL` if the server's `/models`
endpoint reports the loaded model ID.

## Rebuild the RAG index

If source documents or processed knowledge change, rebuild the index from the
RAG starter directory:

```bash
cd fitness_rag_starter
python rag/build_index.py
```

This creates or updates `index_v2/fitness.faiss` and
`index_v2/chunks.json`. Rebuild the index before starting the RAG application
after replacing or adding source documents.

## Data and privacy

- Garmin databases may contain names, GPS locations, health measurements, and
  activity history.
- `.env`, SQLite databases, virtual environments, ZIP archives, and sample
  files are excluded by the repository `.gitignore`.
- Keep local databases and API keys off GitHub and outside shared exports.
- The coaching tools provide general fitness guidance, not medical diagnosis.
  Concerning symptoms or urgent health concerns require appropriate
  professional medical care.

## Troubleshooting

- **Garmin API key error:** confirm `.env` contains
  `GARMIN_PERSONAL_API_KEY` and is at the repository root.
- **Missing Garmin database:** run the sync once or launch the app with the
  bundled demo database.
- **Local model offline:** check port 8001 and ensure `/v1/models` is
  available. The deterministic portal draft remains usable while it is offline.
- **Missing RAG index:** run `python rag/build_index.py` inside
  `fitness_rag_starter/`.
- **FAISS or embedding import error:** activate the virtual environment and
  run `python -m pip install -r requirements.txt`.
- **Garmin HTTP 429:** Garmin's request limit may have been reached. Wait and
  rerun the incremental sync; progress is saved between chunks.
