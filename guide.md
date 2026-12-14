# Automated Multi-ATS Job Scraper & AI Resume Matcher — User Guide

An automated career pipeline that scans company job boards across **Ashby, Greenhouse, Lever, SmartRecruiters, and Workday**, filters roles by title, location, and freshness, downloads full job descriptions *only* for net-new matches, scores them against your resume using **Google Gemini**, generates a tailored cover letter for each role, and emails a collapsible HTML digest.

Because all personal, role, and prompt settings live inside **`config.json`** and **`resume.txt`**, anyone can fork or clone this repository and configure it without modifying `scraper.py`.

---

## 1. Repository Structure

```text
.
├── scraper.py                  # Generic multi-ATS scraper, AI evaluator & HTML email builder
├── config.json                 # Profile settings, ATS endpoints, filters & target companies
├── resume.txt                  # Plain-text version of your resume used by Gemini
├── requirements.txt            # Python dependencies (requests)
├── seen_jobs.db                # SQLite database tracking already-emailed job UIDs
└── .github/
    └── workflows/
        └── daily_digest.yml    # GitHub Actions scheduled workflow
```

---

## 2. One-Shot AI Prompt to Customize `config.json` for Anyone

Copy and paste the prompt below (along with your existing `config.json` and resume text) into Gemini or any AI assistant to generate a complete, ready-to-use `config.json` with zero Python edits:

````markdown
You are configuring a multi-ATS job scraper (`config.json`) for my job search. Update the `profile`, `filters`, and `targets` sections of `config.json` (while keeping the `fetchers` section 100% untouched) based on my details below. Do not modify `scraper.py`—all role, scoring, cover letter, and email branding settings live inside `config.json`.

### 1. My Profile & Resume (`profile`)
- **Target Role (`target_role`):** [e.g., Software Engineer II (SWE-2) / Senior Backend Engineer / Product Manager / ML Engineer]
- **Short Role Badge (`short_role_label`):** [e.g., SWE-2 / Senior SWE / PM / ML]
- **Years of Experience (`years_of_experience`):** [e.g., ~2.9 YoE / New Grad / 6+ YoE]
- **Scoring Rubric Focus (`domain_focus`):** [e.g., tech stack overlap, backend/distributed systems/cloud/AI relevance, and years of experience]
- **Cover Letter Length (`cover_letter_words`):** [e.g., 150-190]
- **Cover Letter Rules (`cover_letter_guidelines`):** [e.g., 3 short paragraphs separated by blank lines. Reference only real experience, systems, and metrics from the candidate's resume—never invent skills or projects.]
- **Email Digest Title (`digest_title`):** [e.g., Daily SWE-2 Job Digest]
- **Email Subject Prefix (`email_subject_prefix`):** [e.g., Daily SWE-2 Digest]
- **Preferred Gemini Models (`gemini_models`):** `["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash", "gemini-2.0-flash-lite"]`
- **Resume Text (to calibrate `filters` and `targets`):**
```text
[Paste plain-text resume here]
```

### 2. Role & Location Filters (`filters`)
- **Include Title Keywords (`title_keywords`):** [e.g., "Software Engineer", "Backend", "Full Stack", "SDE", "Platform"]
- **Exclude Title Keywords (`exclude_title_keywords`):** [e.g., "Intern", "Principal", "Director", "Staff", "Manager", "Frontend", "iOS", "Android", "QA"]
- **Allowed Locations (`location_keywords`):** [e.g., "Bengaluru", "Bangalore", "Chennai", "Hyderabad", "Remote", "India"]
- **Location Priority Order (`location_priority` — highest preference first):** [e.g., "Chennai", "Bengaluru", "Remote", "Hyderabad"]
- **Exclude Locations (`exclude_location_keywords`):** [e.g., "US Only", "San Francisco", "London"]
- **Max Posting Age (`max_age_hours`):** [e.g., 24]
- **Minimum AI Fit Score (`min_match_score`, 0–100):** [e.g., 65]

### 3. Target Companies (`targets`)
Update the `targets` list using `tier` (`1` = top priority, `2` = high priority, `3` = secondary) and the company's ATS (`ashby`, `greenhouse`, `lever`, `smartrecruiters`, or `workday`):
- **Keep from existing config:** [e.g., All / Only Tier 1 & 2 / Remove specific companies]
- **Add new companies (Company Name + Tier + Careers URL or ATS slug):**
  - [e.g., Stripe (Tier 1) - https://stripe.com/jobs]
  - [e.g., Razorpay (Tier 1) - Greenhouse]
  - [e.g., Linear (Tier 1) - Ashby]

### 4. Existing `config.json`
```json
[Paste existing config.json here]
```

### Deliverables
1. Output the complete, valid `config.json` with updated `profile`, `filters`, and `targets` (preserving `fetchers` verbatim).
2. Add per-company `"filters"` overrides inside any target entry that uses non-standard location naming (such as Workday `"IN - KA - Bengaluru"`).
3. Flag any newly added target companies whose ATS slug or Workday `host`/`tenant`/`site` fields should be double-checked.
````

---

## 3. `config.json` Schema Reference

| Section | Key | Purpose |
| :--- | :--- | :--- |
| **`profile`** | `target_role` | Full role title passed to Gemini when evaluating resume fit |
| **`profile`** | `short_role_label` | Compact role badge shown in the HTML email header |
| **`profile`** | `years_of_experience` | Experience level benchmark used in AI scoring |
| **`profile`** | `domain_focus` | Specific technical/domain criteria Gemini weights when scoring |
| **`profile`** | `cover_letter_words` | Target word count range (e.g., `"150-190"`) |
| **`profile`** | `cover_letter_guidelines` | Formatting and anti-hallucination rules for the cover letter |
| **`profile`** | `digest_title` / `email_subject_prefix` | HTML `<title>` and email subject prefix |
| **`profile`** | `gemini_models` | Ordered fallback list of Gemini Flash models |
| **`filters`** | `title_keywords` / `exclude_title_keywords` | Whole-word regex allow/block lists matched against job titles |
| **`filters`** | `location_keywords` / `exclude_location_keywords` | Whole-word regex allow/block lists matched against location + workplace type |
| **`filters`** | `location_priority` | Ordered list ranking cities/remote preference within each company |
| **`filters`** | `max_age_hours` | Maximum posting age in hours (e.g., `24`) |
| **`filters`** | `min_match_score` | Minimum Gemini fit score (`0–100`) required to appear in the digest |
| **`targets`** | `company`, `ats`, `slug`, `tier`, `filters` | Company list with priority tier (`1` = highest) and optional per-company filter overrides |

---

## 4. Finding ATS Slugs for New Companies

To add a new company to `targets` in `config.json`, open their careers page and inspect the job URL:

| ATS Platform | Example Job Board URL | `config.json` Target Entry |
| :--- | :--- | :--- |
| **Ashby** | `https://jobs.ashbyhq.com/linear` | `{"company": "Linear", "ats": "ashby", "slug": "linear", "tier": 1}` |
| **Greenhouse** | `https://boards.greenhouse.io/stripe` | `{"company": "Stripe", "ats": "greenhouse", "slug": "stripe", "tier": 1}` |
| **Lever** | `https://jobs.lever.co/netflix` | `{"company": "Netflix", "ats": "lever", "slug": "netflix", "tier": 1}` |
| **SmartRecruiters** | `https://jobs.smartrecruiters.com/Visa` | `{"company": "Visa", "ats": "smartrecruiters", "slug": "Visa", "tier": 2}` |
| **Workday** | `https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite` | `{"company": "NVIDIA", "ats": "workday", "slug": "nvidia", "host": "nvidia.wd5.myworkdayjobs.com", "tenant": "nvidia", "site": "NVIDIAExternalCareerSite", "tier": 1}` |

---

## 5. Local Setup & CLI Usage

### Prerequisites
- Python **3.10+**
- `requests` library (`pip install requests`)
- A free **Gemini API Key** from [Google AI Studio](https://aistudio.google.com/apikey)
- A **Gmail App Password** (if sending email digests):
  1. Enable **2-Step Verification** on your Google Account.
  2. Go to **Google Account $\rightarrow$ Security $\rightarrow$ App passwords** and generate a 16-character password.

### Environment Variables

**Linux / macOS (Bash/Zsh):**
```bash
export GEMINI_API_KEY="AIzaSy..."
export GMAIL_SENDER="you@gmail.com"
export GMAIL_APP_PASSWORD="abcd efgh ijkl mnop"
export ALERT_TO_EMAIL="you@gmail.com"
```

**Windows (PowerShell):**
```powershell
$env:GEMINI_API_KEY="AIzaSy..."
$env:GMAIL_SENDER="you@gmail.com"
$env:GMAIL_APP_PASSWORD="abcd efgh ijkl mnop"
$env:ALERT_TO_EMAIL="you@gmail.com"
```

### Common CLI Commands

```bash
# 1. Dry-run preview in terminal + generate collapsible HTML preview (does not update seen_jobs.db)
python scraper.py --dry-run --hours 72 --save-html preview.html -d

# 2. Fast keyword-only scan without calling Gemini
python scraper.py --dry-run --skip-ai

# 3. Override location or minimum AI match score on the fly
python scraper.py --location Chennai Remote --min-score 75 --dry-run

# 4. Production email run (updates seen_jobs.db and emails digest)
python scraper.py --mode email
```

---

## 6. Automating Daily Runs with GitHub Actions

GitHub Actions can run the scraper automatically every day for free and commit the updated `seen_jobs.db` back to your repository so you never receive duplicate alerts.

### Step 1: Prepare Your Repository
1. Push `scraper.py`, `config.json`, and `resume.txt` to a **private** GitHub repository (keep it private so your resume and email address stay private).
2. Create `requirements.txt` in the root of your repository:
   ```text
   requests>=2.31.0
   ```

### Step 2: Add Repository Secrets
In your GitHub repository, navigate to **Settings** $\rightarrow$ **Secrets and variables** $\rightarrow$ **Actions** $\rightarrow$ **New repository secret** and add these four secrets:

| Secret Name | Value |
| :--- | :--- |
| `GEMINI_API_KEY` | Your Google AI Studio API key |
| `GMAIL_SENDER` | Gmail address sending the digest (e.g., `alerts@gmail.com`) |
| `GMAIL_APP_PASSWORD` | 16-character Google App Password |
| `ALERT_TO_EMAIL` | Destination email address receiving the digest |

### Step 3: Enable Workflow Write Permissions
So the workflow can persist `seen_jobs.db` after each run:
1. Go to **Settings** $\rightarrow$ **Actions** $\rightarrow$ **General**.
2. Scroll down to **Workflow permissions**.
3. Select **Read and write permissions** and click **Save**.

### Step 4: Create the Workflow File
Create `.github/workflows/daily_digest.yml` in your repository:

```yaml
name: Daily Job Digest

on:
  schedule:
    # Runs daily at 08:30 AM IST (03:00 UTC) and 08:30 PM IST (15:00 UTC)
    - cron: "0 3,15 * * *"
  workflow_dispatch:
    inputs:
      hours:
        description: "Override max_age_hours (leave empty for config default)"
        required: false
        default: ""
      dry_run:
        description: "Dry run (do not update seen_jobs.db)"
        type: boolean
        default: false

permissions:
  contents: write

jobs:
  scrape-and-email:
    runs-on: ubuntu-latest

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"
          cache: "pip"

      - name: Install dependencies
        run: pip install -r requirements.txt

      - name: Run job scraper & send email digest
        env:
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          GMAIL_SENDER: ${{ secrets.GMAIL_SENDER }}
          GMAIL_APP_PASSWORD: ${{ secrets.GMAIL_APP_PASSWORD }}
          ALERT_TO_EMAIL: ${{ secrets.ALERT_TO_EMAIL }}
        run: |
          EXTRA_ARGS=""
          if [ -n "${{ github.event.inputs.hours }}" ]; then
            EXTRA_ARGS="$EXTRA_ARGS --hours ${{ github.event.inputs.hours }}"
          fi
          if [ "${{ github.event.inputs.dry_run }}" = "true" ]; then
            EXTRA_ARGS="$EXTRA_ARGS --dry-run"
          fi
          python scraper.py --mode email --debug $EXTRA_ARGS

      - name: Persist seen_jobs.db
        if: ${{ github.event.inputs.dry_run != 'true' }}
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          if [ -f seen_jobs.db ]; then
            git add seen_jobs.db
            git diff --staged --quiet || git commit -m "chore: update seen_jobs.db [skip ci]"
            git push
          fi
```

### Step 5: Test Manually
1. Open the **Actions** tab in your GitHub repository.
2. Select **Daily Job Digest** on the left $\rightarrow$ click **Run workflow**.
3. Check **Dry run** for your first test (or leave unchecked to receive your first live email) and click **Run workflow**.

---

## 7. How Failure Fallback & Email Digests Work

- **Three-Stage Pipeline:**
  1. **Metadata Scan:** Fetches lightweight job titles/locations in parallel (zero JDs downloaded).
  2. **Filter & Deduplicate:** Filters by title, location, `max_age_hours`, and `seen_jobs.db`.
  3. **Targeted JD + AI Scoring:** Downloads JDs and queries Gemini *only* for net-new filtered matches.
- **Partial-Run Protection:** If Stage 3 hits an API quota limit or network error mid-run, the script still emails all surviving matches from Stage 2 (with an amber status banner explaining which stage completed) and leaves unscored roles unmarked in `seen_jobs.db` so they are automatically scored on the next run.