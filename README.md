![Clinical Text Engine — Rule-based clinical de-identification and normalization API](docs/assets/cover.png)

# Clinical Text De-Identification & Normalization Engine

A lightweight, rule-based **FastAPI** preprocessing service for redacting common identifier patterns, expanding clinical shorthand abbreviations, and splitting unstructured clinical notes into character-bounded chunks for downstream NLP or RAG experimentation.

[Implementation](main.py) · [OpenAPI Schema](openapi.json) · [Stress Test](stress_test.py) · [MIT License](LICENSE)

---

## Overview

Rather than loading neural sequence-labeling models, this service uses pre-compiled regular expressions, an in-memory dictionary of clinical abbreviations, and deterministic paragraph/sentence chunking. It includes a `Mangum` ASGI adapter for AWS Lambda packaging and container/Buildpack configurations (`Dockerfile`, `project.toml`).

> **Scope & Compliance Notice:** This project is a deterministic rule-based prototype, **not** a certified HIPAA or GDPR de-identification solution, and does **not** guarantee complete removal of Protected Health Information (PHI). Do not use it as a standalone privacy control on real patient records.

---

## Features & Rule Catalog

- **Pattern-Based Redaction:** Replaces matched patterns with standardized placeholder tokens:
  - `[REDACTED_ID]` — US SSN formats (`\d{3}-\d{2}-\d{4}`), Italian tax codes (*Codice Fiscale*), and labeled numeric identifiers (`MRN`, `SSN`, `ID`, `Patient ID`, `Record No`, `No.`, `Codice Paziente`).
  - `[REDACTED_NAME]` — Title-prefixed capitalized names (`Patient`, `Doctor`, `Physician`, `Dr.`, `Mr.`, `Mrs.`, `Ms.`, `Name`, `Paziente`, `Medico`, `Dr.ssa`), including hyphenated, apostrophized, and Unicode Latin names.
  - `[REDACTED_DATE]` — Numeric (`MM/DD/YYYY`, `YYYY-MM-DD`) and written English dates (`Month DD, YYYY` / `DD Month YYYY`).
  - `[REDACTED_EMAIL]` — Standard email addresses (`local@domain.tld`).
  - `[REDACTED_PHONE]` — International (`+CC ...`) and 10-digit North American telephone formats.
  - `[REDACTED_HOSPITAL]` — Facility phrases in Italian/European prefix form (`Ospedale`, `Policlinico`, `Clinica`, `Sanatorio`) and English/International suffix form (`Hospital`, `Clinic`, `Medical Center`, `Health Center`, `University Hospital`, `General Hospital`).
- **Clinical Shorthand Normalization:** Case-insensitive word-boundary expansion across **28 shorthand patterns** (`27` canonical medical expansions).
- **Boundary-Aware Character Chunking:** Splits sanitized text along paragraph (`\n\n`), sentence (`.!?`), and whitespace boundaries up to a configurable character budget.

### Supported Clinical Abbreviations

| Category | Shorthand -> Expanded Form |
| :--- | :--- |
| **Conditions** | `HTN` -> hypertension · `DM` -> diabetes mellitus · `CAD` -> coronary artery disease · `CHF` -> congestive heart failure · `CKD` -> chronic kidney disease · `COPD` -> chronic obstructive pulmonary disease · `GERD` -> gastroesophageal reflux disease · `UTI` -> urinary tract infection |
| **Dosage & Frequency** | `BID` -> twice a day · `TID` -> three times a day · `QID` -> four times a day · `QD` -> once a day · `QHS` -> at bedtime · `PRN` -> as needed |
| **Administration Routes** | `PO` -> by mouth · `IV` -> intravenous · `IM` -> intramuscular · `SUBQ` / `s.c.` -> subcutaneous |
| **Vitals, Care & Process** | `BP` -> blood pressure · `HR` -> heart rate · `SOB` -> shortness of breath · `ICU` -> intensive care unit · `ER` -> emergency room · `Dx` -> diagnosis · `Tx` -> treatment · `Rx` -> prescription · `Hx` -> history |

---

## Local Development & Setup

### 1. Install Dependencies

Requires Python `3.11+`:

```bash
git clone https://github.com/NicolaM99/clinical-text-de-identification-normalization-engine.git
cd clinical-text-de-identification-normalization-engine
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Run the FastAPI Server

```bash
uvicorn main:app --host 127.0.0.1 --port 8000
```

- Interactive Swagger UI: `http://127.0.0.1:8000/docs`
- OpenAPI 3.1 specification: [`openapi.json`](openapi.json) (regenerated via `python export_openapi.py`)
- Health check endpoint: `http://127.0.0.1:8000/health`

### 3. Run Locally with Docker

The container image builds on `python:3.10-slim`, runs as a dedicated non-root user (`appuser`), and exposes port `8080`:

```bash
docker build -t clinical-text-engine .
docker run --rm -p 8080:8080 clinical-text-engine
```

### 4. Local Test Suite & Linting

```bash
ruff check .
pytest -v
```

---

## API Reference

### `GET /health`

Returns service health and UTC timestamp (`{"status": "healthy", "timestamp": "..."}`).

### `POST /api/v1/clinical-sanitize`

Redacts matched identifier patterns, expands recognized clinical abbreviations, and segments the resulting text.

#### Request Body (`application/json`)

| Field | Type | Constraints / Default | Semantics |
| :--- | :--- | :--- | :--- |
| `clinical_note` | `string` | *Required*, non-empty, max `100,000` chars | Raw clinical note text (whitespace-only inputs return `HTTP 400`; payloads over `100,000` chars return `HTTP 422` without echoing raw input). |
| `max_tokens` | `integer` | Optional, default `500` (`50`–`5000`) | **Character-length budget (`max_chars`) per output chunk** (named `max_tokens` for API compatibility; measures UTF-8 string length in characters, not LLM subword tokens. Empty/null values coerce to `500`; out-of-range integers return `HTTP 422`). |

#### Verified Local Request & Response Example

```bash
curl --request POST \
  --url http://127.0.0.1:8000/api/v1/clinical-sanitize \
  --header 'Content-Type: application/json' \
  --data '{
    "clinical_note": "Patient: John Doe. Date: 10/12/2021. SSN: 000-12-3456. Presenting with HTN and SOB.",
    "max_tokens": 500
  }'
```

```json
{
  "status": "success",
  "metadata": {
    "processed_chars": 83,
    "chunks_count": 1
  },
  "sanitized_text": "Patient: [REDACTED_NAME]. Date: [REDACTED_DATE]. SSN: [REDACTED_ID]. Presenting with Hypertension and shortness of breath.",
  "normalized_terms_found": [
    "HTN",
    "SOB"
  ],
  "chunks": [
    {
      "chunk_id": 1,
      "text": "Patient: [REDACTED_NAME]. Date: [REDACTED_DATE]. SSN: [REDACTED_ID]. Presenting with Hypertension and shortness of breath."
    }
  ]
}
```

### Python (`httpx`) Client Example

```python
import httpx

url = "http://127.0.0.1:8000/api/v1/clinical-sanitize"
payload = {
    "clinical_note": "Patient: John Doe. Presenting with HTN and DM.",
    "max_tokens": 500,
}

with httpx.Client(timeout=10.0) as client:
    response = client.post(url, json=payload)
    response.raise_for_status()
    print(response.json())
```

---

## Verification & Known Limitations

In isolated local ASGI testing across 50 concurrent synthetic clinical notes (`concurrency = 10`), all 50 requests returned `HTTP 200` with ~13.6 ms mean local in-process execution time and 100% abbreviation expansion accuracy, while highlighting important **rule-based boundaries** users must account for:

- **Name, Contact & Facility Regex Scope:** Name redaction requires an explicit title prefix (`Patient`, `Dr.`, `Paziente`, etc.) followed by capitalized tokens (supporting hyphens, apostrophes, and NFC-normalized Unicode diacritics); unprefixed names, all-uppercase names, and free-form street addresses are **not** captured.
- **Chunking & Input Limits:** `chunk_text()` splits on paragraphs, sentences, whitespace, and hard character slices for unbroken tokens exceeding `max_tokens`, guaranteeing `len(chunk.text) <= max_tokens`. Requests exceeding `100,000` characters are rejected with `HTTP 422`.
- **Application Security & Log Hygiene:** Input payloads are capped at `100,000` characters (`HTTP 422`), custom `422`/`500` handlers strip raw `"input"` payloads and log only structured error types so raw clinical text is never emitted in logs or HTTP error responses, and setting `RAPIDAPI_PROXY_SECRET` enables opt-in constant-time verification of `X-RapidAPI-Proxy-Secret`.
- **Source-Only Status & Cloud Deployment Reference:** No public Cloud Run or RapidAPI hosted instance is currently active; the project is maintained for local reproducibility via FastAPI, OpenAPI 3.1, and Docker. Cloud packaging files (`Dockerfile`, `project.toml` for Google Cloud Buildpacks, `main.handler = Mangum(app)` for AWS Lambda, and the manual `workflow_dispatch` `.github/workflows/rapidapi-sync.yml` spec-sync workflow) are preserved as reference configurations for self-hosted deployments. When running [`stress_test.py`](stress_test.py) locally, set `CLINICAL_API_URL=http://127.0.0.1:8000/api/v1/clinical-sanitize` and test exclusively with synthetic data.

---

## License

Distributed under the [MIT License](LICENSE).
