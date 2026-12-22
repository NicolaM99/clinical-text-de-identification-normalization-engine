import json
from pathlib import Path

import httpx
import pytest

from main import app
from stress_test import AssertionEngine, generate_stress_dataset


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_health_and_backward_compatible_contract() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rh = await client.get("/health")
        assert rh.status_code == 200
        assert rh.json()["status"] == "healthy"

        r_ok = await client.post(
            "/api/v1/clinical-sanitize",
            json={
                "clinical_note": "Patient: John Doe. Date: 10/12/2021. SSN: 000-12-3456. Presenting with HTN and SOB.",
                "max_tokens": 500,
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "success"
        assert body["metadata"] == {"processed_chars": 83, "chunks_count": 1}
        assert body["normalized_terms_found"] == ["HTN", "SOB"]
        assert body["sanitized_text"] == (
            "Patient: [REDACTED_NAME]. Date: [REDACTED_DATE]. SSN: [REDACTED_ID]. "
            "Presenting with Hypertension and shortness of breath."
        )

        # Backward-compatible empty/whitespace validation & max_tokens coercion
        assert (await client.post("/api/v1/clinical-sanitize", json={"clinical_note": "   "})).status_code == 400
        assert (
            await client.post("/api/v1/clinical-sanitize", json={"clinical_note": "Note with HTN.", "max_tokens": ""})
        ).status_code == 200
        assert (
            await client.post("/api/v1/clinical-sanitize", json={"clinical_note": "Note with HTN.", "max_tokens": 49})
        ).status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("raw_note", "must_not_contain", "must_contain"),
    [
        # Reproduced baseline failures (Note 4 and Note 49)
        (
            "Patient Jean-Pierre Doe, DOB: 12/05/1980, SSN: 123-45-6789. History of HTN.",
            ["Jean-Pierre", "Pierre", "Doe", "12/05/1980", "123-45-6789"],
            ["Patient [REDACTED_NAME]", "[REDACTED_DATE]", "[REDACTED_ID]", "Hypertension"],
        ),
        (
            "Admitted on 2024-03-10 under Dr.ssa Jean-Pierre Doe for COPD.",
            ["Jean-Pierre", "Pierre", "Doe", "2024-03-10"],
            ["Dr.ssa [REDACTED_NAME]", "[REDACTED_DATE]", "Chronic Obstructive Pulmonary Disease"],
        ),
        # Apostrophes, compound names, hyphens, and Unicode accents
        (
            "Dr. O'Connor and Paziente Niccolò D'Angelo reviewed BP and HR.",
            ["O'Connor", "Connor", "Niccolò", "D'Angelo", "Angelo"],
            ["Dr. [REDACTED_NAME]", "Paziente [REDACTED_NAME]", "blood pressure", "heart rate"],
        ),
        (
            "Patient Mary Jane Watson and Doctor José García-López reported GERD.",
            ["Mary", "Jane", "Watson", "José", "García", "López"],
            ["Patient [REDACTED_NAME]", "Doctor [REDACTED_NAME]", "Gastroesophageal Reflux Disease"],
        ),
        # Hospitals without swallowing preceding prose or leaking Italian suffixes
        (
            "Patient: John Doe presented to Boston Medical Center on 10/12/2021.",
            ["John", "Doe", "Boston", "10/12/2021"],
            ["Patient: [REDACTED_NAME]", "presented to [REDACTED_HOSPITAL] on [REDACTED_DATE]."],
        ),
        (
            "Paziente Mario Rossi ricoverato presso Clinica Gemelli e Ospedale San Raffaele.",
            ["Mario", "Rossi", "Gemelli", "San Raffaele"],
            ["Paziente [REDACTED_NAME]", "ricoverato presso [REDACTED_HOSPITAL] e [REDACTED_HOSPITAL]."],
        ),
    ],
)
async def test_deidentification_regressions(
    raw_note: str, must_not_contain: list[str], must_contain: list[str]
) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/clinical-sanitize", json={"clinical_note": raw_note, "max_tokens": 500})
        assert resp.status_code == 200
        sanitized = resp.json()["sanitized_text"]
        for leaked in must_not_contain:
            assert leaked not in sanitized, f"Unexpected leak '{leaked}' in: {sanitized}"
        for expected in must_contain:
            assert expected in sanitized, f"Missing '{expected}' in: {sanitized}"


@pytest.mark.anyio
async def test_false_positive_guard_on_clinical_prose() -> None:
    note = "Patient presented with SOB and HTN; Metformin 500mg po bid prescribed. Follow-up PRN."
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/clinical-sanitize", json={"clinical_note": note, "max_tokens": 500})
        assert resp.status_code == 200
        sanitized = resp.json()["sanitized_text"]
        assert "[REDACTED_NAME]" not in sanitized
        assert "[REDACTED_HOSPITAL]" not in sanitized
        assert "Patient presented with shortness of breath and Hypertension" in sanitized
        assert "Metformin 500mg by mouth twice a day prescribed." in sanitized


@pytest.mark.anyio
async def test_synthetic_50_note_stress_suite_zero_leaks() -> None:
    dataset = generate_stress_dataset(50)
    ae = AssertionEngine()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for note in dataset:
            resp = await client.post(
                "/api/v1/clinical-sanitize", json={"clinical_note": note["text"], "max_tokens": 500}
            )
            assert resp.status_code == 200
            body = resp.json()
            ae.check_pii_leak(note["note_id"], body["sanitized_text"], note["pii_targets"])
            ae.check_normalization(note["note_id"], body["normalized_terms_found"], note["expected_abbrevs"])
            for chunk in body["chunks"]:
                assert len(chunk["text"]) <= 500
    assert ae.failures == [], f"Unexpected failures: {ae.failures}"


@pytest.mark.anyio
async def test_optional_proxy_secret_preserves_backward_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"clinical_note": "Patient John Doe with HTN.", "max_tokens": 500}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Default (unset): open for backward compatibility
        monkeypatch.delenv("RAPIDAPI_PROXY_SECRET", raising=False)
        assert (await client.post("/api/v1/clinical-sanitize", json=payload)).status_code == 200

        # 2. Configured: enforces X-RapidAPI-Proxy-Secret
        monkeypatch.setenv("RAPIDAPI_PROXY_SECRET", "synthetic-test-secret-123")
        assert (await client.post("/api/v1/clinical-sanitize", json=payload)).status_code == 403
        assert (
            await client.post(
                "/api/v1/clinical-sanitize",
                json=payload,
                headers={"X-RapidAPI-Proxy-Secret": "wrong-secret"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/clinical-sanitize",
                json=payload,
                headers={"X-RapidAPI-Proxy-Secret": "synthetic-test-secret-123"},
            )
        ).status_code == 200


def test_committed_openapi_schema_matches_live_app() -> None:
    committed = json.loads(Path("openapi.json").read_text(encoding="utf-8"))
    assert committed == app.openapi()
