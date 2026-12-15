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

Clone the repository and run the following from its root:

```bash
git clone <repository-url>
cd ee542_final_project
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

On Windows, activate the environment with:

```powershell
.venv\Scripts\Activate.ps1
```

The RAG index and its source knowledge base are included in the repository.
Garmin databases, portal account databases, and API-key encryption files are
local data and are not included in a fresh clone. You can launch the portal
without them, but you will need to connect a Garmin account to populate
workouts and health metrics.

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

### Log in and set up a client account

On its first launch, the portal creates local demo accounts from the default
roster in `code/garmin-ingest/app.py`. The demo usernames are `anchal`,
`blake`, `kendal`, `lily`, `riley`, and `bryn`; each uses the initial password
`demo1234`. These accounts and credentials are for local demonstration only.
New trainers register with the trainer sign-up code `coach-2026`. Change these
defaults in the application before making a copy available to other people;
do not expose this prototype with its demo credentials on a public network.
It is not configured as a production authentication service.

Clients can create an account from the login page, choose a trainer, and
optionally provide a Garmin Personal API key during signup. They can also add
or replace their key after logging in, on the **Connect Garmin** page in the
client portal. The portal checks the key with Garmin, stores it encrypted,
and syncs that client's data in the background. A client can use **Sync now**
to refresh data later. A trainer's `.env` key is not needed for a client to
connect their own Garmin account.

Replacing a saved key removes that client's existing synced Garmin database
and starts a fresh sync. Disconnecting Garmin removes the saved key and that
client's synced Garmin database; existing trainer feedback is retained.

## Using the portal

After logging in, clients and trainers see different navigation menus. A
client must have a Garmin account connected for workout metrics and the
AI Coach Chat to use their training history. Trainers select one of their
assigned clients from the sidebar; their review and message pages apply to
that selected client.

### Client workflow

1. **Connect Garmin**: add a Personal API key if you have not already done so.
   The portal validates it and syncs data in the background. Use **Sync now**
   to refresh it later. If this local installation has a demo database
   assigned to your account, you may see workouts before connecting your own
   account.
2. **Summary**: review recent activity totals, the automatic “rest or train”
   guidance, and your trainer's latest recommendation. Treat readiness
   guidance as a general signal, not medical advice.
3. **Latest Workout**: see the most recent session's recorded metrics and
   whether your trainer has reviewed it.
4. **History**: filter recorded workouts by activity and date range, and
   inspect training totals and trends.
5. **Coach Feedback**: read feedback your trainer has approved and sent for
   your workouts.
6. **AI Coach Chat**: ask questions about training or recovery. Answers use
   connected Garmin data and retrieved research; use the **Research sources**
   expander to inspect citations. Your trainer can review the conversation
   and publish an update that appears in the chat. This feature requires the
   local OpenAI-compatible LLM server described below.
7. **Message Trainer**: send a direct message to your current trainer.
   **Change Trainer** lets you choose another trainer; confirm the data-sharing
   consent shown before switching. Existing feedback and AI chat history are
   retained, while direct messages remain in the original conversation.

### Trainer workflow

1. **Review Workouts**: choose a client in the sidebar, then select a workout
   from the review queue. Inspect the recorded workout metrics and available
   training context, edit the suggested AI draft as needed, and select
   **Approve & Send**. The approved note becomes visible to the client under
   **Coach Feedback**. Turn on **Show all workouts** to expand beyond the
   initially displayed recent sessions.
2. **Workout History**: review a client's activity history and trends, then
   open any workout for review or to edit previously sent feedback.
3. **Client Messages**: communicate directly with the selected client.
4. **AI Coaching Review**: read the client's AI Coach Chat conversations and
   their research sources. Mark an answer reviewed, or edit and **Publish
   update to client** to add your guidance to the client's chat. The AI answer
   is shown immediately to the client; your published update follows it.
5. **AI / Knowledge Base**: upload a coaching document (TXT, MD, or PDF; up to
   2 MB), stage it, then approve it before it can inform future AI answers.
   Approved notes can be deactivated or deleted here; they are trainer
   guidance, separate from the shared research index.
6. **Edit Profile**: update your program name, specialties, description,
   coaching approach, and profile photo shown to clients.

Workout feedback drafts are generated from recorded workout analytics even
when the LLM is offline. The optional coach-voice rewrite and AI Coach Chat
need the local LLM server; chat also needs the RAG index and connected Garmin
data. Review AI-generated content before relying on or publishing it.

## Run the standalone RAG coach

```bash
cd fitness_rag_starter
streamlit run app.py
```

Open `http://localhost:8501`. This interface reads the built FAISS index from
`fitness_rag_starter/index_v2/` and structured Garmin context from the default
`code/garmin-ingest/data/garmin.db` when available. It does not use a portal
client's separate Garmin database. The first run may download the embedding
model (`all-MiniLM-L6-v2`), so internet access may be needed once.

The command-line RAG demo is also available:

```bash
cd fitness_rag_starter
python chatbot.py
```

## Add Garmin data

This `.env` method is for running the ingestion CLI directly (for example,
to populate the shared/default local database). For a portal client account,
prefer entering the key in the portal as described above so the data is
associated with that client.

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

After syncing or otherwise supplying a Garmin database, inspect it with:

```bash
cd code/garmin-ingest
python demo.py --db data/garmin.db --goal endurance
```

The optional `python demo.py --sample` mode requires a local `sample.json`;
that file is intentionally not included in a fresh clone.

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
  activity history. A fresh clone creates local app data when first used;
  database files are not populated by cloning the repository.
- `.env`, local `data/` directories, virtual environments, ZIP archives, and
  sample files are excluded by the repository `.gitignore`. The RAG index
  under `fitness_rag_starter/index_v2/` is tracked.
- Keep local databases and API keys off GitHub and outside shared exports.
- The coaching tools provide general fitness guidance, not medical diagnosis.
  Concerning symptoms or urgent health concerns require appropriate
  professional medical care.

## Local database layout

The portal uses separate SQLite files for sensor data, account/workflow data,
and AI-coaching history. They are created as needed under
`code/garmin-ingest/data/`:

| File | Main tables / contents | Purpose |
|---|---|---|
| `garmin.db` | `activities`, `daily_health` | Default/demo Garmin data used by the ingestion package. |
| `garmin/<username>.db` | `activities`, `daily_health` | Separate Garmin data store for a client who connects their own key in the portal. |
| `feedback.db` | `users`, `feedback`, `direct_messages`, `trainer_profiles` | Portal accounts and roles, trainer/client assignment, approved workout feedback, messages, and trainer profiles. |
| `ai_coach.db` | `exchanges`, `trainer_notes` | RAG coaching questions/answers, retrieved-source metadata, trainer edits/reviews, and trainer notes. |
| `secret.key` | Fernet encryption key | Used by the portal to encrypt client Garmin keys stored in `feedback.db`. Keep this file private and backed up securely with the database; without it, saved API keys cannot be decrypted. |

In the Garmin databases, `activities` has one row per Garmin activity
(`activity_id` primary key), including activity type, start times, distance,
duration, heart rate, power, training load, and the original Garmin summary
JSON. `daily_health` has one row per calendar date and combines sleep, HRV,
and daily summary metrics; the original API payloads are retained in
`sleep_json`, `hrv_json`, and `daily_json`. Sleep and HRV refer to the night
ending on that date; daily summary values refer to that calendar day. Missing
measurements remain null rather than being treated as zero.

Portal passwords are stored as salted hashes. Client Garmin keys are encrypted
with `secret.key`; do not commit, email, or lose that file. Back up the local
database files and encryption key together if you need to preserve portal
accounts and data. Avoid sharing local databases, since they contain personal
health and account information.

## Troubleshooting

- **Garmin API key error:** confirm `.env` contains
  `GARMIN_PERSONAL_API_KEY` and is at the repository root.
- **Portal cannot save a client's Garmin key:** ensure installation completed
  from the root `requirements.txt`, which includes `cryptography`.
- **No workouts after cloning:** no personal Garmin database is included.
  Connect a client's key from the portal, or create the root `.env` and run
  the CLI sync to populate `code/garmin-ingest/data/garmin.db`.
- **Local model offline:** check port 8001 and ensure `/v1/models` is
  available. The deterministic portal draft remains usable while it is offline.
- **Missing RAG index:** run `python rag/build_index.py` inside
  `fitness_rag_starter/`.
- **FAISS or embedding import error:** activate the virtual environment and
  run `python -m pip install -r requirements.txt`.
- **Garmin HTTP 429:** Garmin's request limit may have been reached. Wait and
  rerun the incremental sync; progress is saved between chunks.
