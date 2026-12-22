import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

import main
from main import MAX_CLINICAL_NOTE_CHARS, ClinicalSanitizer, app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_all_redaction_categories_and_determinism() -> None:
    sanitizer = ClinicalSanitizer()
    note = (
        "Patient: Jean-Pierre O'Connor, Email: jp.oconnor@example-clinic.org, "
        "Phone: +39 02 1234567 / (555) 123-4567, SSN: 123-45-6789, "
        "CF: RSSMRA85M01H501Z, MRN: 987654, DOB: 12/05/1980, "
        "Admitted: 2024-03-10, Follow-up: May 5, 2024 and 15 Oct 2024 "
        "at Boston Medical Center and Clinica Gemelli under Dr. José García-López."
    )
    first = sanitizer.de_identify(note)
    second = sanitizer.de_identify(note)
    assert first == second

    for leaked in [
        "Jean-Pierre",
        "O'Connor",
        "jp.oconnor@example-clinic.org",
        "+39 02 1234567",
        "(555) 123-4567",
        "123-45-6789",
        "RSSMRA85M01H501Z",
        "987654",
        "12/05/1980",
        "2024-03-10",
        "May 5, 2024",
        "15 Oct 2024",
        "Boston Medical Center",
        "Clinica Gemelli",
        "José",
        "García-López",
    ]:
        assert leaked not in first, f"Unexpected leak '{leaked}' in: {first}"

    for token in [
        "[REDACTED_NAME]",
        "[REDACTED_EMAIL]",
        "[REDACTED_PHONE]",
        "[REDACTED_ID]",
        "[REDACTED_DATE]",
        "[REDACTED_HOSPITAL]",
    ]:
        assert token in first


def test_regex_precedence_and_clinical_false_positive_guards() -> None:
    sanitizer = ClinicalSanitizer()

    # Email containing title/abbreviation substrings must redact as a single email token
    deid_email = sanitizer.de_identify("Contact dr.smith@er-clinic.org for records.")
    norm_email, terms = sanitizer.normalize_and_clean(deid_email)
    assert norm_email == "Contact [REDACTED_EMAIL] for records."
    assert "ER" not in terms

    # SSN and dates must not be misclassified as phone numbers; BP vitals must be preserved
    deid_ids = sanitizer.de_identify("SSN: 123-45-6789, Date: 10/12/2021, BP 120/80, Phone: 555-867-5309.")
    assert "SSN: [REDACTED_ID]" in deid_ids
    assert "Date: [REDACTED_DATE]" in deid_ids
    assert "BP 120/80" in deid_ids
    assert "Phone: [REDACTED_PHONE]" in deid_ids

    # Clinical eponyms, herbs, lead-in headings, and prepositions must not be falsely redacted
    clinical_prose = (
        "Patient History of Parkinson's disease and Alzheimer's disease. "
        "Patient Denies taking Saint John's wort. "
        "In Hospital for 3 days; The Clinic confirmed stable vitals. "
        "Reviewed with Patient\nHypertension controlled."
    )
    deid_prose = sanitizer.de_identify(clinical_prose)
    assert "[REDACTED_NAME]" not in deid_prose
    assert "[REDACTED_HOSPITAL]" not in deid_prose
    assert "Parkinson's disease" in deid_prose
    assert "Alzheimer's disease" in deid_prose
    assert "Saint John's wort" in deid_prose
    assert "In Hospital for 3 days" in deid_prose
    assert "The Clinic confirmed" in deid_prose


def test_unicode_nfd_diacritics_normalized_before_name_redaction() -> None:
    sanitizer = ClinicalSanitizer()
    # Decomposed NFD form: e + combining acute (\u0301), i + combining acute, o + combining acute
    nfd_note = "Doctor Jose\u0301 Garci\u0301a-Lo\u0301pez evaluated Paziente Niccolo\u0300 D'Angelo for HTN."
    deid = sanitizer.de_identify(nfd_note)
    assert "Jose" not in deid
    assert "Garci" not in deid
    assert "Niccolo" not in deid
    assert "Angelo" not in deid
    assert "Doctor [REDACTED_NAME] evaluated Paziente [REDACTED_NAME] for HTN." == deid


def test_chunking_edge_cases() -> None:
    sanitizer = ClinicalSanitizer()

    assert sanitizer.chunk_text("", max_chars=50) == []
    assert sanitizer.chunk_text("   \n\n\t  ", max_chars=50) == []

    with pytest.raises(ValueError, match="positive integer"):
        sanitizer.chunk_text("Sample text.", max_chars=0)

    # Single unbroken token longer than max_chars must be hard-sliced to uphold invariant
    unbroken = "A" * 135
    chunks = sanitizer.chunk_text(unbroken, max_chars=50)
    assert [len(c.text) for c in chunks] == [50, 50, 35]
    assert [c.chunk_id for c in chunks] == [1, 2, 3]
    assert "".join(c.text for c in chunks) == unbroken

    # Mixed prose + unbroken token + single newlines
    mixed = f"Start note.\n{'B' * 65}\nEnd note with HTN."
    mixed_chunks = sanitizer.chunk_text(mixed, max_chars=50)
    assert all(len(c.text) <= 50 for c in mixed_chunks)
    assert any("B" * 50 == c.text for c in mixed_chunks)


@pytest.mark.anyio
async def test_oversized_input_rejected_without_echoing_payload() -> None:
    oversized_marker = "SYNTHETIC_SENSITIVE_MARKER_999"
    oversized_note = oversized_marker + (" a" * ((MAX_CLINICAL_NOTE_CHARS // 2) + 50))
    assert len(oversized_note) > MAX_CLINICAL_NOTE_CHARS

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/clinical-sanitize",
            json={"clinical_note": oversized_note, "max_tokens": 500},
        )
        assert resp.status_code == 422
        assert oversized_marker not in resp.text
        detail = resp.json()["detail"]
        assert isinstance(detail, list) and len(detail) >= 1
        assert all("input" not in err for err in detail)

        # Boundary: exact MAX_CLINICAL_NOTE_CHARS is accepted
        boundary_note = ("Note with HTN. " * ((MAX_CLINICAL_NOTE_CHARS // 15) + 1))[:MAX_CLINICAL_NOTE_CHARS]
        assert len(boundary_note) == MAX_CLINICAL_NOTE_CHARS
        resp_ok = await client.post(
            "/api/v1/clinical-sanitize",
            json={"clinical_note": boundary_note, "max_tokens": 500},
        )
        assert resp_ok.status_code == 200
        body = resp_ok.json()
        assert body["metadata"]["processed_chars"] == len(boundary_note.strip())
        assert all(len(c["text"]) <= 500 for c in body["chunks"])


@pytest.mark.anyio
async def test_logging_and_errors_never_expose_raw_clinical_text(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_marker = "SYNTHETIC_PATIENT_SECRET_TOKEN_XYZ"
    note = f"Patient: John Doe ({secret_marker}) with HTN."

    transport = httpx.ASGITransport(app=app)
    with caplog.at_level(logging.INFO, logger="clinical-sanitize-engine"):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Successful processing
            r_ok = await client.post("/api/v1/clinical-sanitize", json={"clinical_note": note, "max_tokens": 500})
            assert r_ok.status_code == 200

            # 2. Validation error (422 on max_tokens)
            r_422 = await client.post("/api/v1/clinical-sanitize", json={"clinical_note": note, "max_tokens": 10})
            assert r_422.status_code == 422
            assert secret_marker not in r_422.text

            # 3. Simulated internal error containing raw note text in exception message
            def _boom(_text: str) -> str:
                raise RuntimeError(f"boom while reading {secret_marker}")

            monkeypatch.setattr(main.engine, "de_identify", _boom)
            r_500 = await client.post("/api/v1/clinical-sanitize", json={"clinical_note": note, "max_tokens": 500})
            assert r_500.status_code == 500
            assert secret_marker not in r_500.text
            assert r_500.json()["detail"] == "An internal error occurred while processing the clinical note."

    all_logs = "\n".join(record.getMessage() for record in caplog.records)
    assert secret_marker not in all_logs
    assert "John Doe" not in all_logs


@pytest.mark.anyio
async def test_concurrent_requests_have_no_shared_state_leakage() -> None:
    transport = httpx.ASGITransport(app=app)
    abbrevs = [("HTN", "Hypertension"), ("SOB", "shortness of breath"), ("COPD", "Chronic Obstructive Pulmonary Disease"), ("GERD", "Gastroesophageal Reflux Disease")]

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def _call(idx: int) -> tuple[int, dict[str, object]]:
            abbr, _expanded = abbrevs[idx % len(abbrevs)]
            note = (
                f"Patient: SynthUser{idx} Alpha{idx}, Email: user{idx}@example.test, "
                f"Phone: +1 555 100 {1000 + idx}, SSN: {100 + idx}-12-{1000 + idx}, "
                f"Date: 2024-01-{(idx % 28) + 1:02d}. Marker-{idx} with {abbr}."
            )
            resp = await client.post("/api/v1/clinical-sanitize", json={"clinical_note": note, "max_tokens": 100})
            assert resp.status_code == 200
            return idx, resp.json()

        results = await asyncio.gather(*(_call(i) for i in range(40)))

    for idx, body in results:
        abbr, expanded = abbrevs[idx % len(abbrevs)]
        sanitized = str(body["sanitized_text"])
        assert f"Marker-{idx}" in sanitized
        assert expanded in sanitized
        assert body["normalized_terms_found"] == [abbr]
        assert f"SynthUser{idx}" not in sanitized
        assert f"user{idx}@example.test" not in sanitized
        assert f"{100 + idx}-12-{1000 + idx}" not in sanitized
        assert "[REDACTED_EMAIL]" in sanitized
        assert "[REDACTED_PHONE]" in sanitized
        assert "[REDACTED_ID]" in sanitized
        assert "[REDACTED_DATE]" in sanitized
        chunks = body["chunks"]
        assert isinstance(chunks, list) and len(chunks) >= 1
        assert all(len(c["text"]) <= 100 for c in chunks)


def test_openapi_schema_includes_input_limit_and_matches_committed_file() -> None:
    live = app.openapi()
    committed = json.loads(Path("openapi.json").read_text(encoding="utf-8"))
    assert committed == live
    note_schema = live["components"]["schemas"]["ClinicalSanitizeRequest"]["properties"]["clinical_note"]
    assert note_schema["maxLength"] == MAX_CLINICAL_NOTE_CHARS
