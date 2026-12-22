import hmac
import json
import logging
import os
import re
import time
import unicodedata

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from mangum import Mangum
from pydantic import BaseModel, Field, field_validator

MAX_CLINICAL_NOTE_CHARS = 100_000

# --- Structured Logging Setup ---
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("clinical-sanitize-engine")


def log_info(event: str, details: dict[str, object]) -> None:
    logger.info(json.dumps({"event": event, "timestamp": time.time(), **details}))


def log_error(event: str, details: dict[str, object]) -> None:
    logger.error(json.dumps({"event": event, "timestamp": time.time(), **details}))


def verify_optional_proxy_secret(request: Request) -> None:
    """Enforce X-RapidAPI-Proxy-Secret only when RAPIDAPI_PROXY_SECRET is configured."""
    expected_secret = os.environ.get("RAPIDAPI_PROXY_SECRET", "").strip()
    if not expected_secret:
        return
    provided_secret = request.headers.get("x-rapidapi-proxy-secret", "")
    if not provided_secret or not hmac.compare_digest(provided_secret, expected_secret):
        log_error("auth_failure", {"reason": "Invalid or missing proxy secret"})
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: invalid or missing proxy authentication header.",
        )


# --- Pydantic Schemas ---
class ClinicalSanitizeRequest(BaseModel):
    clinical_note: str = Field(
        ...,
        max_length=MAX_CLINICAL_NOTE_CHARS,
        description="Raw, unstructured clinical note to be de-identified and normalized.",
        examples=[
            "Patient: John Doe, 45yo male, presented to Boston Medical Center on 10/12/2021. SSN: 000-12-3456. Complaining of SOB."
        ],
    )
    max_tokens: int | None = Field(
        500,
        description="Maximum character length for each structural chunk.",
        ge=50,
        le=5000,
    )

    @field_validator("max_tokens", mode="before")
    @classmethod
    def coerce_empty_str(cls, v: object) -> int:
        if v == "" or v is None or v == {}:
            return 500
        try:
            return int(v)  # type: ignore[arg-type]
        except (ValueError, TypeError):
            return 500


class ChunkItem(BaseModel):
    chunk_id: int = Field(..., description="Sequential index of the chunk.")
    text: str = Field(..., description="Sanitized and normalized text snippet of the chunk.")


class MetadataInfo(BaseModel):
    processed_chars: int = Field(..., description="Total characters processed from the input note.")
    chunks_count: int = Field(..., description="Total number of chunks generated.")


class ClinicalSanitizeResponse(BaseModel):
    status: str = Field("success", description="Status of the operation.")
    metadata: MetadataInfo = Field(..., description="Execution metadata.")
    sanitized_text: str = Field(..., description="Entire sanitized and normalized text.")
    normalized_terms_found: list[str] = Field(
        ..., description="Unique medical abbreviations normalized during processing."
    )
    chunks: list[ChunkItem] = Field(
        ..., description="List of semantic text chunks for downstream RAG pipeline ingestion."
    )


# --- Clinical Processing Engine ---
class ClinicalSanitizer:
    def __init__(self) -> None:
        # 1. Clinical Abbreviation Mapping (Case-Insensitive)
        self.abbrev_map: dict[str, tuple[str, str]] = {
            r"\bb\.?i\.?d\.?\b": ("twice a day", "bid"),
            r"\bq\.?d\.?\b": ("once a day", "qd"),
            r"\bp\.?r\.?n\.?\b": ("as needed", "PRN"),
            r"\bhtn\b": ("Hypertension", "HTN"),
            r"\bdm\b": ("Diabetes Mellitus", "DM"),
            r"\bt\.?i\.?d\.?\b": ("three times a day", "tid"),
            r"\bq\.?i\.?d\.?\b": ("four times a day", "qid"),
            r"\bp\.?o\.?\b": ("by mouth", "po"),
            r"\bi\.?v\.?\b": ("intravenous", "iv"),
            r"\bi\.?m\.?\b": ("intramuscular", "im"),
            r"\bs\.?c\.?\b": ("subcutaneous", "subq"),
            r"\bsubq\b": ("subcutaneous", "subq"),
            r"\bdx\b": ("diagnosis", "Dx"),
            r"\btx\b": ("treatment", "Tx"),
            r"\brx\b": ("prescription", "Rx"),
            r"\bhx\b": ("history", "Hx"),
            r"\bbp\b": ("blood pressure", "BP"),
            r"\bhr\b": ("heart rate", "HR"),
            r"\bicu\b": ("Intensive Care Unit", "ICU"),
            r"\ber\b": ("Emergency Room", "ER"),
            r"\bsob\b": ("shortness of breath", "SOB"),
            r"\bcad\b": ("Coronary Artery Disease", "CAD"),
            r"\bckd\b": ("Chronic Kidney Disease", "CKD"),
            r"\bcopd\b": ("Chronic Obstructive Pulmonary Disease", "COPD"),
            r"\bgerd\b": ("Gastroesophageal Reflux Disease", "GERD"),
            r"\buti\b": ("Urinary Tract Infection", "UTI"),
            r"\bchf\b": ("Congestive Heart Failure", "CHF"),
            r"\bq\.?h\.?s\.?\b": ("at bedtime", "qhs"),
        }

        self.compiled_abbrevs = [
            (re.compile(pattern, re.IGNORECASE), repl, canonical)
            for pattern, (repl, canonical) in self.abbrev_map.items()
        ]

        # 2. Pre-compiled De-identification Regexes
        # Emails
        self.email_re = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

        # SSN (US 3-2-4 format) & Codice Fiscale
        self.ssn_re = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
        self.cf_re = re.compile(
            r"\b[A-Z]{6}\d{2}[A-EHLMPR-T][0-9LMNPQRSTV]{2}[A-Z][0-9LMNPQRSTV]{3}[A-Z]\b",
            re.IGNORECASE,
        )

        # Dates (MM/DD/YYYY, YYYY-MM-DD, Month DD YYYY, DD Month YYYY)
        self.date_re1 = re.compile(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b")
        self.date_re2 = re.compile(r"\b\d{4}[/-]\d{1,2}[/-]\d{1,2}\b")
        self.date_re3 = re.compile(
            r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December|"
            r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b",
            re.IGNORECASE,
        )
        self.date_re4 = re.compile(
            r"\b\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December|"
            r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4}\b",
            re.IGNORECASE,
        )

        # Phone numbers (international +CC ... and 10-digit North American formats).
        # Runs after SSN, IDs, and Dates to avoid collisions with 9-digit SSNs, dates, or vitals (e.g. 120/80).
        self.phone_re = re.compile(
            r"(?<!\w)\+\d{1,3}[ \t.-](?:\(\d{1,4}\)[ \t.-]?)?\d{2,4}[ \t.-]\d{3,8}(?:[ \t.-]\d{2,4})?\b"
            r"|(?:\(\d{3}\)[ \t.-]?|\b\d{3}[ \t.-])\d{3}[ \t.-]\d{4}\b"
        )

        # IDs (MRN, SSN, ID, Patient ID, Record No, etc.)
        self.ids_re = re.compile(
            r"\b(?:MRN|SSN|ID|Patient ID|Record No|No\.|Codice Paziente)\s*[:#-]?\s*[\d-]+\b",
            re.IGNORECASE,
        )

        # Patient & Doctor names with standard medical titles / prefix labels.
        # Supports compound names (up to 3 parts), hyphens (Jean-Pierre, García-López),
        # apostrophes (O'Connor, D'Angelo), and Unicode Latin letters (José, Niccolò, Müller).
        upper = r"A-Z\u00C0-\u00D6\u00D8-\u00DE"
        lower = r"a-z\u00DF-\u00F6\u00F8-\u00FF"
        name_token = (
            rf"(?:[{upper}]['\u2019][{upper}][{lower}]+(?:-[{upper}][{lower}]+)*"
            rf"|[{upper}][{lower}]+(?:['\u2019-][{upper}]?[{lower}]+)*)"
        )
        non_name_next = (
            r"(?!(?:Admitted|Presented|Complaining|Diagnosed|Treated|Discharged|Referred|"
            r"Scheduled|History|Follow|Clinical|Prescribed|Reported|Denies|Stable|Summary|"
            r"Assessment|Plan|Date|Phone|Email|Italian|DOB|SSN|MRN)\b)"
        )
        self.prefixed_names_re = re.compile(
            rf"\b((?i:Dr\.ssa|Doctor|Physician|Patient|Paziente|Medico|Name|Mrs\.|Mr\.|Ms\.|Dr\.|Dr))"
            rf"([ \t]*:?[ \t]+)"
            rf"({non_name_next}{name_token}(?:[ \t]+{non_name_next}{name_token}){{0,2}})"
        )

        # Hospitals, clinics, and medical centers:
        # 1) Italian/European prefix form (e.g., "Clinica Gemelli", "Ospedale San Raffaele", "Ospedale Umberto I")
        hosp_word = rf"(?:St\.|San|Santa|Monte|Umberto|[IVX]{{1,4}}|[{upper}][{lower}.'-]+)"
        self.hospitals_prefix_re = re.compile(
            rf"\b(?:Ospedale|Policlinico|Clinica|Sanatorio)(?:[ \t]+{hosp_word}){{1,4}}\b"
        )
        # 2) English/International suffix form (e.g., "Boston Medical Center", "St. Jude General Hospital")
        # Consumes only capitalized proper-noun tokens immediately preceding the facility suffix,
        # avoiding leading sentence prepositions/articles (e.g., "In Hospital", "The Clinic").
        non_hosp_lead = r"(?!(?:The|At|In|On|To|From|By|For|With|Under|After|Before|During)\b)"
        self.hospitals_suffix_re = re.compile(
            rf"\b{non_hosp_lead}(?:(?:St\.|Mount|Mt\.|[{upper}][{lower}.'-]+)[ \t]+){{1,4}}"
            r"(?:General[ \t]+Hospital|Medical[ \t]+Center|Health[ \t]+Center|University[ \t]+Hospital|Hospital|Clinic)\b"
        )

        # Stray punctuation or dangling symbols (orphan hyphens, dashes, slashes, etc.)
        self.orphan_re = re.compile(r"[ \t]+[-–—_/\\*]{1,3}[ \t]+")

        # Sentence boundary splitter for chunk_text (avoids splitting on titles like Dr., Mr.)
        self.sentence_end_re = re.compile(
            r"(?<!\bDr)(?<!\bMr)(?<!\bMrs)(?<!\bMs)(?<!\bProf)(?<!\bvs)(?<!\b[A-Z])(?<=[.!?])\s+"
        )

    def de_identify(self, text: str) -> str:
        # Canonical NFC normalization so decomposed diacritics (e.g. Jose\u0301) match Latin ranges
        text = unicodedata.normalize("NFC", text)

        # Step 1: Mask Email addresses first to prevent partial name/abbreviation collisions
        text = self.email_re.sub("[REDACTED_EMAIL]", text)

        # Step 2: Mask SSN and Tax ID
        text = self.ssn_re.sub("[REDACTED_ID]", text)
        text = self.cf_re.sub("[REDACTED_ID]", text)

        # Step 3: Mask Patient IDs / MRN
        text = self.ids_re.sub("[REDACTED_ID]", text)

        # Step 4: Mask prefixed Patient/Doctor names (preserving prefix and colon formatting)
        text = self.prefixed_names_re.sub(
            lambda m: (
                f"{m.group(1)}: [REDACTED_NAME]"
                if ":" in m.group(2)
                else f"{m.group(1)} [REDACTED_NAME]"
            ),
            text,
        )

        # Step 5: Mask Dates
        text = self.date_re1.sub("[REDACTED_DATE]", text)
        text = self.date_re2.sub("[REDACTED_DATE]", text)
        text = self.date_re3.sub("[REDACTED_DATE]", text)
        text = self.date_re4.sub("[REDACTED_DATE]", text)

        # Step 6: Mask Phone numbers (after SSN/IDs/Dates)
        text = self.phone_re.sub("[REDACTED_PHONE]", text)

        # Step 7: Mask Hospital/Clinic Names (prefix and suffix forms without swallowing prose)
        text = self.hospitals_prefix_re.sub("[REDACTED_HOSPITAL]", text)
        text = self.hospitals_suffix_re.sub("[REDACTED_HOSPITAL]", text)

        return text

    def normalize_and_clean(self, text: str) -> tuple[str, list[str]]:
        found_terms: list[str] = []

        # Apply static abbreviation expansion
        for pattern_re, repl, canonical in self.compiled_abbrevs:
            if pattern_re.search(text):
                found_terms.append(canonical)
                text = pattern_re.sub(repl, text)

        # Clean orphan special characters
        text = self.orphan_re.sub(" ", text)

        # Normalize double/horizontal spaces but preserve single/double newlines
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)

        # Remove any leading/trailing spaces
        text = text.strip()

        return text, sorted(set(found_terms))

    def chunk_text(self, text: str, max_chars: int = 500) -> list[ChunkItem]:
        if max_chars <= 0:
            raise ValueError("max_chars must be a positive integer.")
        if not text or not text.strip():
            return []

        paragraphs = text.split("\n\n")
        units: list[str] = []

        # Break text down into structural units (paragraphs or sentences)
        for para in paragraphs:
            para = para.strip()
            if not para:
                continue

            if len(para) <= max_chars:
                units.append(para)
            else:
                # If paragraph exceeds max_chars, split into sentences
                sentences = self.sentence_end_re.split(para)
                for sentence in sentences:
                    sentence = sentence.strip()
                    if not sentence:
                        continue

                    if len(sentence) <= max_chars:
                        units.append(sentence)
                    else:
                        # Fallback: if sentence itself is longer than max_chars, split on whitespace
                        # and hard-slice any single unbroken token exceeding max_chars.
                        words = sentence.split()
                        current_sub: list[str] = []
                        current_sub_len = 0
                        for word in words:
                            if len(word) > max_chars:
                                if current_sub:
                                    units.append(" ".join(current_sub))
                                    current_sub = []
                                    current_sub_len = 0
                                for idx in range(0, len(word), max_chars):
                                    units.append(word[idx : idx + max_chars])
                                continue

                            sep_len = 1 if current_sub else 0
                            if current_sub_len + sep_len + len(word) <= max_chars:
                                current_sub.append(word)
                                current_sub_len += sep_len + len(word)
                            else:
                                units.append(" ".join(current_sub))
                                current_sub = [word]
                                current_sub_len = len(word)
                        if current_sub:
                            units.append(" ".join(current_sub))

        # Re-assemble structural units into chunks up to max_chars
        chunks: list[ChunkItem] = []
        current_chunk: list[str] = []
        current_len = 0
        chunk_id = 1

        for unit in units:
            unit_len = len(unit)
            separator_len = 1 if current_chunk else 0

            if current_len + separator_len + unit_len > max_chars:
                if current_chunk:
                    chunks.append(ChunkItem(chunk_id=chunk_id, text=" ".join(current_chunk)))
                    chunk_id += 1
                    current_chunk = [unit]
                    current_len = unit_len
                else:
                    chunks.append(ChunkItem(chunk_id=chunk_id, text=unit))
                    chunk_id += 1
            else:
                current_chunk.append(unit)
                current_len += separator_len + unit_len

        if current_chunk:
            chunks.append(ChunkItem(chunk_id=chunk_id, text=" ".join(current_chunk)))

        return chunks


# --- FastAPI App Initialization ---
app = FastAPI(
    title="Clinical Text De-Identification & Normalization Engine",
    description="Rule-based FastAPI service for clinical text de-identification, abbreviation normalization, and chunking.",
    version="1.0.0",
)

# Instantiate the engine globally to leverage warm serverless execution contexts
engine = ClinicalSanitizer()


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Return standard 422 details without echoing raw clinical_note input payloads."""
    sanitized_errors = [
        {k: v for k, v in err.items() if k != "input"}
        for err in exc.errors()
    ]
    log_error("validation_failure", {"error_count": len(sanitized_errors)})
    return JSONResponse(
        status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
        content={"detail": jsonable_encoder(sanitized_errors)},
    )


@app.get("/health", status_code=status.HTTP_200_OK)
async def health_check() -> dict[str, object]:
    """Health check endpoint for container probes and API status validation."""
    return {"status": "healthy", "timestamp": time.time()}


@app.post(
    "/api/v1/clinical-sanitize",
    response_model=ClinicalSanitizeResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_optional_proxy_secret)],
)
async def sanitize_clinical_text(request: ClinicalSanitizeRequest) -> ClinicalSanitizeResponse:
    """
    Asynchronously ingest raw clinical notes, de-identify, normalize, and chunk
    the content for downstream vector indexing and RAG pipeline integration.
    """
    start_time = time.time()
    raw_note = request.clinical_note.strip()

    # Validation: reject empty notes
    if not raw_note:
        log_error("validation_failure", {"reason": "Empty clinical_note provided"})
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The input 'clinical_note' field cannot be empty or whitespace only.",
        )

    try:
        # Step 1: De-identification (Privacy Masking)
        de_identified_text = engine.de_identify(raw_note)

        # Step 2: Clinical Normalization (Abbreviation expansion + orphan symbol cleanup)
        sanitized_text, normalized_terms_found = engine.normalize_and_clean(de_identified_text)

        # Step 3: Semantic & Structural Chunking
        max_chars = request.max_tokens if request.max_tokens is not None else 500
        chunks = engine.chunk_text(sanitized_text, max_chars=max_chars)

        latency_ms = (time.time() - start_time) * 1000

        log_info(
            "processing_success",
            {
                "input_chars": len(raw_note),
                "output_chars": len(sanitized_text),
                "chunks_count": len(chunks),
                "latency_ms": latency_ms,
            },
        )

        return ClinicalSanitizeResponse(
            status="success",
            metadata=MetadataInfo(
                processed_chars=len(raw_note),
                chunks_count=len(chunks),
            ),
            sanitized_text=sanitized_text,
            normalized_terms_found=normalized_terms_found,
            chunks=chunks,
        )

    except HTTPException:
        raise
    except Exception as exc:
        log_error("internal_processing_error", {"error_type": type(exc).__name__})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An internal error occurred while processing the clinical note.",
        ) from exc


# --- Serverless Handler Adapter ---
# Expose Mangum wrapper to bridge ASGI to AWS Lambda API Gateway / Function URL events.
# For Google Cloud Functions, the FastAPI 'app' instance can be referenced directly.
handler = Mangum(app)
