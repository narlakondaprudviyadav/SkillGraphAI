# SkillGraph AI — Career Intelligence Platform

This project continues the existing Flask application. It includes student accounts and profiles, a configurable role catalogue, explainable SGRE career analysis, a document vault with PDF text/OCR extraction, progress and goals, and CSV reporting.

## Current environment

The project targets Python 3.11+ (the included hosting runtime is Python 3.12), PostgreSQL 18, and Tesseract OCR for scanned files. PostgreSQL is mandatory for normal startup. SQLite is available only when explicitly selected for isolated tests with `SKILLGRAPH_DB_MODE=sqlite`; the app never silently falls back after a PostgreSQL error.

## Windows setup for the existing PostgreSQL database

The existing local database is `skillgraph_ai` on `127.0.0.1:5432`. Start the Windows service named `postgresql-x64-18` before running the app. Check readiness with:

```powershell
& 'C:\Program Files\PostgreSQL\18\bin\pg_isready.exe' -h 127.0.0.1 -p 5432
```

In pgAdmin, confirm the database role and password that can connect to `skillgraph_ai`. In the project folder, copy the example and edit the local file:

```powershell
Copy-Item .env.example .env
notepad .env
```

Set `DATABASE_URL` to `postgresql://ROLE:URL_ENCODED_PASSWORD@127.0.0.1:5432/skillgraph_ai` and replace `SKILLGRAPH_SECRET` with a private random value. Do not paste credentials into chat or commit `.env`. The example file contains placeholders only. If the password contains URL-reserved characters, percent-encode them in the URL.

Install the project in an isolated environment using the installed Python 3.11 executable:

```powershell
$python = "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe"
& $python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
python -m spacy download en_core_web_sm
```

Start the app and check its database readiness endpoint:

```powershell
python app.py
```

Open http://127.0.0.1:5000/healthz. A connected app returns `{"status":"ok","database":"postgres"}`. Startup initializes the schema and indexes without dropping existing tables or records. A database outage causes a clear startup error; it does not switch databases.

## Account access and email configuration

Registration uses email and password and signs the student in immediately; email delivery is not required to create or use an account. Passwords remain securely hashed. The legacy `email_verified` field and any old verification-token records are retained for database compatibility, but are no longer used to block access. Password recovery still sends a single-use, 24-hour reset link and requires an operational email sender.

For local Gmail password-recovery email, enable 2-Step Verification, create a Google App Password, copy `.env.example` to `.env`, and set `EMAIL_PROVIDER=smtp`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `APP_BASE_URL=http://127.0.0.1:5000`, and `DEMO_EMAIL_MODE=false`. Do not commit `.env`.

Render Free blocks outbound SMTP ports 465 and 587. To send password-reset messages from Render Free, configure an HTTPS email API provider such as Resend with `EMAIL_PROVIDER=resend`, `RESEND_API_KEY`, and a provider-approved `RESEND_FROM`. If you do not own a verified sender domain, email providers may restrict delivery to test recipients; reset-email delivery to other users then remains unavailable. Set `APP_BASE_URL=https://skillgraphai.onrender.com` in Render so reset links point to the deployed app. Keep all provider credentials in the host's private environment settings.

## Preserve and migrate existing SQLite records

Before importing data, stop the app and make copies of `skillgraph.db` and the `uploads` directory. Configure `.env` for PostgreSQL and run the importer against an **empty** application schema:

```powershell
python migrate_sqlite_to_postgres.py
```

The importer refuses to copy into non-empty application tables, copies old tables in dependency order, preserves IDs, and advances PostgreSQL identity sequences. The upload files live outside the database; keep/copy the matching `uploads` directory into the deployed application. Back up PostgreSQL before any migration attempt.

## Run regression tests

Tests use a uniquely named temporary SQLite database and never connect to the PostgreSQL database or modify the real `skillgraph.db`:

```powershell
python -m unittest discover -s tests -v
```

The suite contains regression checks covering explicit database selection/health, email-independent registration and login, password recovery, CSRF-protected authentication, profile persistence, document ownership, upload and reanalysis flows, embedded-text PDFs, scanned PDFs and PNG/JPG OCR (using Tesseract), certificate field extraction, PostgreSQL schema translation and migration safeguards, deterministic SGRE scoring, progress-aware gap ordering, hypothetical career simulation without profile writes, CSV formula-injection handling, responsive navigation rules, and MLP feature construction. PostgreSQL DDL translation and migration safety are checked with isolated tests; the suite does not connect to or modify your configured PostgreSQL database. A real PostgreSQL smoke check is available at `/healthz` when the locally configured database is running.

## Document intelligence and SGRE

- Text PDFs use embedded text. Scanned PDFs and images use Tesseract OCR. Install the Windows OCR executable and English language data from the [UB Mannheim Tesseract installer](https://github.com/UB-Mannheim/tesseract/wiki); Python packages do not install that executable.
- spaCy adds named-entity candidates for people, organizations, and dates when `en_core_web_sm` is installed. Existing labelled patterns and skill-dictionary matching remain the fallback. OCR and extracted fields must be reviewed by the student.
- Career roles and weighted skill requirements live in `career_roles.json`, so the catalogue can be edited without changing route code. It now includes 20 project-maintained role baselines, with skill tags, prerequisites, project ideas, and learning sources. These are guidance examples, not a measured job-market sample or hiring guarantee; role needs vary by employer and location. The career search filters by role, skills, and project keywords.
- Career Explorer can optionally search current India listings via Adzuna. Register for an Adzuna developer key and set `ADZUNA_APP_ID` and `ADZUNA_APP_KEY` in `.env` locally and in Render's environment settings. The app calls the API only from the server, caches search results briefly, displays Adzuna attribution, and links to the source listing. With no credentials, the role catalogue continues to work and the page explains the missing setup. The free developer key is intended for API evaluation; read Adzuna's current terms before running an ongoing public listing service, and never commit real credentials.
- ESCO and O*NET are potential follow-up sources for importing a much larger occupation/skills catalogue. They are not silently presented as if already integrated: ESCO is Europe-oriented and O*NET describes the U.S. labor market, so a region label and source citation should accompany any future imported profiles.
- Saved skill learning progress now affects which gaps rise to the top of the roadmap. The Career Explorer shows role prerequisites, and Career Simulation compares hypothetical skill/evidence changes without saving them into a student's profile.
- Skill Match is the weighted mean of stored skill proficiency over the selected role's required skills. Placement Readiness is a separate heuristic: 60% Skill Match + 15% CGPA normalized to 10 + 25% capped project/internship/certificate evidence. It is not a placement prediction.
- An optional supervised MLP workflow is provided in `train_mlp.py` and `career_mlp.py`. It predicts a career-role label from labeled profile examples; it does not perform OCR, and it remains inactive until a real model is trained. No real training data, trained model, accuracy score, or prediction is bundled.

For a pipeline demonstration only, `generate_demo_mlp_data.py` can create synthetic role-shaped rows from the project's own skill weights. These are not real students, resumes, job-market observations, or reliable training evidence. The trainer writes a separate demo artifact, and the application deliberately never loads or displays it. Any metrics from this demo only measure the synthetic exercise. Friends creating accounts or filling profiles do not train the model; the app stores their profiles for their own use. Training from user data would require informed opt-in consent, an appropriate role label, data minimization/de-identification, and a controlled offline training and evaluation process before a model is deployed.

```powershell
python generate_demo_mlp_data.py
python train_mlp.py demo_synthetic_mlp_training.csv
```

To train a model that the app can use, follow the real labeled-data workflow below. Do not use the synthetic demo output for a real prediction claim or deployment.

### Optional MLP training workflow

Collect consented and suitably de-identified examples containing profile features and a defensible `target_role` label. Do not use student data without permission. The CSV header contains `target_role`, `cgpa`, `project_count`, `internship_count`, `certificate_count`, and one `skill::<catalogue skill>` proficiency column for each skill in `career_roles.json`.

```powershell
python -m pip install -r requirements-mlp.txt
python train_mlp.py --write-template
# Fill mlp_training_template.csv with real labeled examples, then save a private copy such as training_data.csv
python train_mlp.py training_data.csv
```

The trainer requires at least 40 rows, two role classes, and five examples per class. It reports stratified held-out accuracy and macro F1, then writes a local artifact to `models/career_recommender.joblib`. The app displays a clearly labeled experimental suggestion only when that artifact is present. Review the dataset and holdout results before using a model; confidence is not a placement probability. Treat the joblib artifact as trusted local code and never load a model from an unknown source.

Career Simulation (`/simulation`) calculates hypothetical skill and evidence changes without persisting them. The prerequisite map is curated per role; it is a learning aid rather than a complete industry ontology.

## Deployment notes

Set `DATABASE_URL`, `SKILLGRAPH_SECRET`, and `APP_ENV=production` as private host environment variables. The included `Procfile` uses Gunicorn. Configure durable private object storage and backups before deploying multiple instances; this prototype still stores uploads on the local filesystem. Review data retention, HTTPS, access, and the target host's database networking before using real student records.
# GitHub and Neon deployment

This app is already PostgreSQL-backed. To deploy with Neon, create a Neon project and database, then copy its pooled or direct connection string from the Neon dashboard. Add it to the hosting provider as the `DATABASE_URL` environment variable (do not commit it): `postgresql://USER:PASSWORD@HOST/DBNAME?sslmode=require`. Keep the query parameters supplied by Neon, especially `sslmode=require`; URL-encode reserved characters in the password.

Set these production environment variables in the hosting dashboard:

- `DATABASE_URL`: Neon connection string.
- `SKILLGRAPH_SECRET`: a newly generated random value of at least 32 characters.
- `APP_ENV`: `production` (enables secure session cookies).
- `SPACY_MODEL`: `en_core_web_sm` (optional NLP model; install it in the build environment if required).
- `APP_BASE_URL`: `https://skillgraphai.onrender.com` (used to create password-reset links).
- `SMTP_HOST`: `smtp.gmail.com`; `SMTP_PORT`: `465`.
- `SMTP_USER` and `SMTP_FROM`: the Gmail sender address.
- `SMTP_PASSWORD`: a Google App Password (local SMTP only).
- `EMAIL_PROVIDER`: `resend` for Render Free; `smtp` for local Gmail.
- `RESEND_API_KEY` and `RESEND_FROM`: Resend key and verified sender for Render.
- `DEMO_EMAIL_MODE`: `false` (never enable demo mail in production).

The repository includes `Procfile` for Gunicorn and `/healthz` for a database connectivity check. The database schema is created on app startup. Do not run the SQLite migration utility against Neon unless the Neon application schema is empty and you have a backup; it refuses to import into populated target tables.

The current prototype saves uploaded files to local disk. That storage is ephemeral on many hosts, so uploaded documents may disappear after a restart or redeploy. Use private persistent/object storage before relying on uploads in production. Tesseract OCR also needs its native executable installed by the host; Python requirements alone do not install it. Documents still work when only embedded PDF text is available.

## Push to GitHub

Create an empty GitHub repository, then from this project folder run:

```powershell
git init -b main
git add .
git status --short
git commit -m "Prepare SkillGraph AI for deployment"
git remote add origin https://github.com/YOUR_ACCOUNT/YOUR_REPOSITORY.git
git push -u origin main
```

Before committing, confirm `.env`, `.venv`, uploads and local database files are not staged. `.gitignore` excludes these private/local files. Connect that repository to your hosting provider and set the environment variables above in its dashboard.
