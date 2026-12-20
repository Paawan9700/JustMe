# Alphavox

Alphavox pulls one speaker out of a long YouTube video. Paste a link, listen to a short sample of each voice, pick the person you want, and get back a video of only that person's parts, with the audio and a transcript. It can also list the stock recommendations that person made, as a CSV.

It is built for people who follow one analyst or guest on long shows with several speakers, mainly Hindi–English (Hinglish) stock-market broadcasts, where one expert may speak for a few minutes across a 2–3 hour show.

> **Naming:** the repository, Python packages and Modal app are called **JustMe**; the product the user sees is **Alphavox**. Both names refer to the same project.

## Features

- **Speaker extraction.** WhisperX (`large-v3`) transcribes the video and pyannote works out who speaks when. Each speaker gets a short identification clip to choose from.
- **Keeps all of the chosen speaker's words.** At render time, a voice-print check recovers sentences that diarization credited to the wrong speaker. Cut points are padded and nearby segments are bridged, so speech isn't clipped.
- **Favourite voices.** Users can save a speaker. Alphavox then recognises that voice in new videos and suggests it first.
- **Insights.** Gemini reads the final audio in two passes and writes a CSV of the speaker's stock recommendations. Anything that is only a view, not a recommendation, is dropped.
- **Google sign-in, private jobs.** Each user sees only their own videos; admins can see everyone's.
- **Usage limits.** Non-admins get 5 videos per day (IST) and up to 5 hours per video. Failed jobs don't count.

## How it works

```
Frontend (React, Vercel) → Backend (FastAPI, Render) → MongoDB + Cloudflare R2
                                    |
                                    | modal.Function.spawn(job_id)
                                    v
                        Worker (Modal, A10G GPU) ←→ MongoDB + Cloudflare R2
```

1. The user submits a YouTube URL. The backend validates it, creates a job in MongoDB and starts the `process_video` function on Modal.
2. The worker downloads the video with yt-dlp (360p or lower), extracts the audio with ffmpeg, then runs WhisperX and pyannote.
3. The worker cuts a short sample of each speaker, uploads them to R2 and marks the job `AWAITING_SELECTION`.
4. The user picks a speaker. The backend starts `render_video`.
5. The worker cuts and joins the chosen speaker's segments with ffmpeg. It uploads `final.mp4`, `final_audio.m4a` and `transcription.txt`, deletes the source video and audio, and marks the job `DONE`.
6. The frontend polls `GET /api/jobs/{id}` every 3 seconds to show progress and download links.
7. Optionally, the user clicks **Generate Insights**. The backend sends the final audio to Gemini and uploads `recommendations.csv`.

Job states:

```
QUEUED → DOWNLOADING → EXTRACTING_AUDIO → DIARIZING → GENERATING_SNIPPETS
       → AWAITING_SELECTION → RENDERING → DONE        (any state → FAILED)
```

The backend never imports worker code and never touches large media. It starts Modal functions by name only, so it deploys without torch or WhisperX. GPU containers run only while a job is running, so an idle app costs nothing on Modal.

## Tech stack

| Part | Technology |
|---|---|
| Frontend | React 18 (Create React App), Tailwind CSS, Framer Motion, React Router |
| Backend | FastAPI, Motor (async MongoDB), Google sign-in with our own JWT sessions, Google Gemini |
| Worker | Modal (A10G GPU), WhisperX, pyannote.audio, yt-dlp, ffmpeg, pymongo, boto3 |
| Storage | MongoDB Atlas, Cloudflare R2 (S3-compatible) |
| Hosting | Vercel (frontend), Render (backend), Modal (worker) |

## Repository layout

```
frontend/            React app (pages/, components/, lib/ for the API client and auth)
backend/
  server.py          uvicorn entry point (re-exports app.main:app)
  app/api/           routes: jobs, auth, favorites, usage
  app/services/      job logic, auth, limits, favourites, Modal dispatch, R2, Gemini insights
  scripts/           one-off maintenance scripts
  tests/
worker/
  modal_app.py       Modal image and the process_video / render_video / seed_cache functions
  tasks/             pipeline stages: ingest, audio, diarize, snippets, voiceprints, reclaim, render
  tasks/pipeline.py  orchestration shared by Modal and the legacy Celery path
  utils/             ffmpeg helpers, R2 client, proxy pool, yt-dlp runner
  tests/
  README.md          full worker deployment guide
shared/              code used by both backend and worker: job states, R2 keys, voice-print maths
memory/PRD.md        original product spec (historical; the code is the source of truth)
```

## Getting started

### Prerequisites

- Python 3.11+ and Node.js 18+
- A MongoDB database and a Cloudflare R2 bucket
- A [Modal](https://modal.com) account (`pip install modal && modal token new`)
- A Hugging Face read token, with the licences accepted for **both** [`pyannote/speaker-diarization-3.1`](https://huggingface.co/pyannote/speaker-diarization-3.1) and [`pyannote/segmentation-3.0`](https://huggingface.co/pyannote/segmentation-3.0)
- A Google OAuth Web client ID for sign-in
- A Gemini API key (optional; only needed for insights)

### Backend

```bash
python -m venv venv
./venv/bin/pip install -r backend/requirements.txt
cd backend
uvicorn server:app --host 0.0.0.0 --port 8001
```

Settings are read from `backend/.env`, which is gitignored. The main ones:

| Variable | Purpose |
|---|---|
| `MONGO_URL`, `DB_NAME` | MongoDB connection |
| `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`, `R2_ENDPOINT_URL` | Cloudflare R2 (the endpoint is the account URL, without the bucket) |
| `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` | Lets the backend start the deployed Modal functions |
| `GOOGLE_CLIENT_ID`, `AUTH_JWT_SECRET` | Google sign-in and session tokens |
| `ADMIN_EMAILS`, `ALLOWED_EMAILS`, `BLOCKED_EMAILS`, `OPEN_SIGNUP` | Who may sign in |
| `USER_DAILY_VIDEO_LIMIT`, `USER_MAX_VIDEO_HOURS`, `MAX_VIDEO_HOURS` | Usage limits (defaults 5, 5 and 15) |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | Insights. Production uses `gemini-3-flash-preview` |

Check it is up with `curl http://localhost:8001/health`.

### Frontend

```bash
cd frontend
npm install
npm start          # dev server on http://localhost:3000
npm run build      # production build
```

Set `REACT_APP_BACKEND_URL` and `REACT_APP_GOOGLE_CLIENT_ID` in `frontend/.env`. Create React App bakes these in at build time, so changing them in Vercel needs a redeploy. The OAuth client's authorised JavaScript origins must include `http://localhost:3000` for local sign-in.

### Worker (Modal)

The worker reads its settings from a Modal secret named `justme-secrets`: `MONGO_URL`, `DB_NAME`, the four `R2_*` values and `HF_TOKEN` are required. `YOUTUBE_PROXY` (one or more proxy URLs, comma-separated) and `MAX_VIDEO_HOURS` are optional.

```bash
modal run worker/modal_app.py      # once: download the model weights into the cache volume
modal deploy worker/modal_app.py   # deploy process_video and render_video
```

After every `modal deploy`, restart the backend. It caches handles to the deployed functions.

See [`worker/README.md`](worker/README.md) for the full walkthrough, including the Modal secret and the legacy Celery/RunPod setup.

### Tests

The tests cover pure logic only, with no network, GPU or real database, and run in about a second. Run them from the repository root so `shared`, `worker` and `backend` import correctly:

```bash
./venv/bin/python -m pytest -q worker/tests backend/tests
```

## Deployment

| Component | Where | How |
|---|---|---|
| Frontend | Vercel | `npm run build` in `frontend/` |
| Backend | Render | the FastAPI app in `backend/` (`uvicorn server:app`) |
| Worker | Modal | `modal deploy worker/modal_app.py`, then restart the backend |

Notes:

- `process_video` runs at most 3 containers at once and `render_video` at most 2. Extra jobs queue. These caps limit spending.
- Each proxy in `YOUTUBE_PROXY` serves one download at a time. A blocked download is retried on another proxy (`worker/utils/proxy_pool.py`).
- R2 uses two prefixes. `ephemeral/{job_id}/` holds the source video, audio and samples; the code deletes it once rendering finishes, and a short lifecycle rule catches crashed jobs. `jobs/{job_id}/` holds the final outputs and is kept.
- `worker/requirements.txt` installs an unpinned ML stack. Any edit to it rebuilds Modal's pip layer and can silently upgrade torch or pyannote, which can break diarization. Change it with care.

## License

No license has been chosen. All rights reserved.
