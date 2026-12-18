# SkillPath — AI Skill Diagnostic & Journey Roadmap

A Flask web app that generates role-specific technical diagnostics, checks confidence calibration, builds scroll-animated learning roadmaps with Ebbinghaus forgetting-curve revision dates, and tracks readiness progress over time.

## Project Structure

```text
skillpath/
├── app.py                 # Flask backend, AI integration, SQLite/Postgres DB
├── requirements.txt       # Python dependencies
├── Procfile               # Render / Gunicorn start command
├── .env                   # Your private keys (never commit to Git)
├── .env.example           # Template for environment variables
├── users.db               # Local SQLite database
├── static/
│   ├── css/style.css      # Navy & Beige theme, animations, PDF print CSS
│   ├── js/app.js          # Journey scroll engine, gauge, task persistence
│   └── img/logo.svg       # SkillPath logo & favicon
└── templates/
    ├── base.html          # Shared layout & animated ambient background
    ├── home.html          # Sign in / Sign up / Google OAuth
    ├── setup.html         # Target role, company, and skill tags
    ├── test.html          # 10-question diagnostic with confidence check
    ├── result.html        # Readiness report, PDF print, share, journey roadmap
    ├── review.html        # Filterable question-by-question answer review
    ├── history.html       # Progress chart & assessment archive
    ├── forgot.html        # Request password reset link
    ├── reset.html         # Set new password
    └── not_found.html     # Private/missing report page
```

## Quick Start in VS Code

1. Open the folder `C:\Users\kiran\.gemini\antigravity\scratch\skillpath` in VS Code (`File -> Open Folder...`).
2. Open the VS Code terminal (`Ctrl + ~`) and install dependencies (optional if using a virtual environment):
   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
3. Configure `.env` (see below), then run:
   ```powershell
   python app.py
   ```
4. Visit `http://127.0.0.1:5000`.

## Environment Variables (`.env`)

| Variable | Required | Description |
|---|---|---|
| `GEMINI_API_KEY` | Yes | API key from Google AI Studio |
| `SECRET_KEY` | Yes | Random long secret string for Flask sessions & reset tokens |
| `GEMINI_MODEL` | No | Defaults to `gemini-flash-latest` |
| `USE_SEARCH` | No | Set to `1` to enable live Google Search grounding (paid Gemini tier) |
| `DATABASE_URL` | Hosting | PostgreSQL URL on Render/Railway so data survives restarts |
| `GOOGLE_CLIENT_ID` | Optional | Google OAuth 2.0 Client ID |
| `GOOGLE_CLIENT_SECRET` | Optional | Google OAuth 2.0 Client Secret |
| `SMTP_HOST` | Optional | e.g. `smtp.gmail.com` for password reset emails |
| `SMTP_PORT` | Optional | `587` |
| `SMTP_USER` | Optional | Your sender email address |
| `SMTP_PASS` | Optional | Your Gmail App Password (16-character code) |
