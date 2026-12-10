# 🚀 Cloud Deployment Guide: Plant Tracker (Render + Supabase)

This guide walks you through deploying the **Plant Watering & Consumption Velocity Tracker** module to **Render** with a **Supabase PostgreSQL** database, making it accessible from your phone or any browser anywhere in the world.

---

## 1. Supabase Database Setup (Frankfurt `eu-central-1`)

1. **Sign in / Sign up**: Go to [supabase.com](https://supabase.com) and create or open your project in **Frankfurt (`eu-central-1`)** (closest region to Israel; keep your Render web service in Frankfurt as well for low latency).
2. **Retrieve Connection String (Session Pooler)**:
   - In your Supabase dashboard, click **Connect** (or **Project Settings** → **Database**).
   - Select **Session Pooler** (IPv4-compatible for Render; port `5432` — avoid Transaction Pooler port `6543` with SQLAlchemy unless prepared statements are disabled, and **do not** use the direct `db.<project-ref>.supabase.co` URI on Render since it is IPv6-only).
   - Depending on your Supabase project, the pooler host uses `aws-0` or `aws-1` (for `apartment-eu` / project ref `ossxxdvesfxonwwtizah`, it is `aws-1-eu-central-1.pooler.supabase.com`):
     ```
     postgresql://postgres.ossxxdvesfxonwwtizah:[YOUR-PASSWORD]@aws-1-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=require
     ```
   - Replace `[YOUR-PASSWORD]` with your actual Supabase database password (note: `database.py` also enforces `sslmode=require` automatically for remote hosts).
3. **Automatic Table Creation & Verification**:
   - You **do not** need to manually run any SQL scripts! When the application boots, SQLAlchemy executes `Base.metadata.create_all()`, automatically creating all tables (`plants`, `watering_logs`, `app_config`, `grocery_items`, `meals`, etc.) and seeding initial starter data if empty.
   - To verify connectivity and row counts from your terminal (without committing secrets), run:
     ```powershell
     py scripts/verify_supabase.py
     ```
   - To copy existing data from an old PostgreSQL or SQLite database into an empty Supabase target:
     ```powershell
     $env:SOURCE_DATABASE_URL = "postgresql://..."
     $env:TARGET_DATABASE_URL = "postgresql://postgres.ossxxdvesfxonwwtizah:[YOUR-PASSWORD]@aws-1-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=require"
     py scripts/copy_database.py            # dry run
     py scripts/copy_database.py --apply    # copy rows + reset Postgres sequences
     ```

---

## 2. Deploy to Render

### Option A: Using `render.yaml` (Blueprint)
1. Push your repository to GitHub or GitLab.
2. In [render.com](https://dashboard.render.com), click **New +** → **Blueprint**.
3. Select your repository. Render will automatically detect `render.yaml` (configured with `DATABASE_URL` `sync: false` so it never provisions an expiring free Render Postgres database).
4. In the environment variable prompt (or **Environment** tab of the web service), paste your Supabase **Session Pooler** connection string for `DATABASE_URL`.
5. Click **Apply**. Render will install `requirements.txt` and launch the service!

### Option B: Manual Web Service Creation
1. In Render Dashboard, click **New +** → **Web Service**.
2. Connect your Git repository.
3. Configure the following settings:
   - **Environment**: `Python 3`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `uvicorn plants_app:app --host 0.0.0.0 --port $PORT`
4. In the **Environment Variables** tab, add:
   - `DATABASE_URL` = `postgresql://postgres.[project-ref]:[YOUR-PASSWORD]@aws-1-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=require`
5. Click **Deploy Web Service**.

> **Note on URL schemes**: `database.py` automatically normalizes `postgres://` and `postgresql://` to `postgresql+psycopg2://` and enforces `sslmode=require` for remote hosts.

### Move Render to Frankfurt (Match `apartment-eu` Supabase Region)
Render's `region: frankfurt` setting in `render.yaml` only applies when a service is first created from a Blueprint (existing Oregon services stay in Oregon):
1. In Render Dashboard, click **New +** → **Blueprint** and select this repository to create a fresh web service in **Frankfurt** from `render.yaml`.
2. Copy/set your environment variables (`DATABASE_URL`, `APP_PASSCODE`, `SECRET_KEY`, `GEMINI_API_KEY`, and optional `MISTRAL_API_KEY` / `GROQ_API_KEY`) on the new service.
3. Wait for deploy to finish and verify `GET https://<new-service>.onrender.com/health` returns `200` with `"database_connected": true`.
4. Once verified (and any custom URL / cronjob is updated), delete the old Oregon web service.

---

## 3. Uptime & Keep-Alive (Render + Supabase)

Supabase Free projects pause after **7 days** without real database activity, and Render Free web services spin down after **15 minutes** of inactivity (taking ~30–50 seconds to cold-start):

- **Built-in GitHub Actions workflow**: [.github/workflows/keep-alive.yml](.github/workflows/keep-alive.yml) pings `/health` twice daily (`06:00` and `18:00` UTC) with a 90s timeout and retries. Each `/health` hit runs `SELECT 1` and periodically updates `last_keepalive_ping` in `app_config`, keeping Supabase active and alerting you if the database disconnects.
- **External cronjob / UptimeRobot settings**:
  - **URL**: `https://apartment-hub-2mke.onrender.com/health`
  - **Method**: `GET` or `HEAD`
  - **Timeout**: **≥ 60 seconds** (shorter timeouts like 10s or 30s will false-fail during Render cold starts)
  - **Schedule**: Every **10–14 minutes** to keep Render warm, or **once daily** if you only want to prevent Supabase from pausing.

---

## 4. Multi-Provider AI Setup (Avoiding 429 Rate Limits)

Receipt photo scanning and Brain Dump automatically fail over across configured providers in `AI_PROVIDER_ORDER` (`gemini,mistral,groq,openrouter`) within `AI_TOTAL_TIMEOUT_SECONDS` (default `80`s) using a per-model cooldown circuit-breaker:

1. **Gemini** (`GEMINI_API_KEY`): Primary multimodal model (`gemini-3.8-flash` → `gemini-3.5-flash-lite`).
2. **Mistral AI** (`MISTRAL_API_KEY`, free Experiment tier, phone verification only): ~60 RPM with native Vision (`ministral-14b-2512`). Great primary or backup for Israeli receipt photos.
3. **Groq** (`GROQ_API_KEY`, free tier, no card): Fast `whisper-large-v3-turbo` transcription for Hebrew/English Brain Dump voice (includes a Hebrew grocery hint prompt; set `GROQ_WHISPER_LANGUAGE=he` to force Hebrew or leave unset for mixed Hebrew/English auto-detect) + `meta-llama/llama-4-scout-17b-16e-instruct` vision backup.
4. **OpenRouter** (`OPENROUTER_API_KEY`, optional): Universal OpenAI-compatible backup.

Add any of `MISTRAL_API_KEY`, `GROQ_API_KEY`, or `OPENROUTER_API_KEY` in Render Dashboard → **Environment** to activate automatic failover (or set `AI_PROVIDER_ORDER=mistral,gemini,groq` to try Mistral first).

---

## 5. Accessing from Your Mobile Phone

1. Once Render finishes deployment, your app will have a live HTTPS URL:
   ```
   https://apartment-hub-2mke.onrender.com/plants
   ```
2. Open that URL on your mobile phone browser (Chrome on Android, Safari on iOS).
3. **PWA / Add to Home Screen**:
   - **Android (Chrome)**: Tap the 3-dot menu → **"Install app"** or **"Add to Home screen"**.
   - **iOS (Safari)**: Tap the Share button → **"Add to Home Screen"**.
4. You now have a standalone, full-screen mobile app icon on your phone!

---

## 6. Local Execution (Hybrid Mode)

When developing or running locally on your home network:
- If `DATABASE_URL` is **not set**, the app automatically falls back to a high-performance local SQLite database (`plants_tracker.db` in WAL mode).
- Run the Shared Apartment Hub server:
  ```bash
  python plants_app.py
  ```
- On startup, uvicorn binds `0.0.0.0:8000` so devices on your home Wi-Fi can connect without any internet dependency.
