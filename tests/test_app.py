import asyncio
from io import BytesIO

from fastapi import UploadFile
from fastapi.testclient import TestClient

from app.main import (
    MAX_COLUMNS, MAX_ROWS, AppInputError, PreviewRequest, analyze_upload,
    parse_csv_text, preview, preview_upload, run_analysis, _compute_input_fingerprint, app,
)
from app.session import approve_session, create_session, get_session, store_prepared, cleanup_expired


SAMPLE = """month,product,selling_price,quantity
2026-01,Rice,48,10
2026-02,Rice,52,12
2026-03,Rice,55,13
"""


def test_parse_csv_text_reads_in_memory_dataset():
    frame = parse_csv_text(SAMPLE)
    assert frame.shape == (3, 4)
    assert list(frame.columns) == ["month", "product", "selling_price", "quantity"]


def test_analysis_returns_result_and_evidence():
    result = run_analysis(SAMPLE, "What is the average selling_price?")
    assert result["status"] == "ok"
    assert result["evidence"]["operation"] == "aggregate"
    assert abs(result["evidence"]["records"][0]["selling_price__mean"] - (155 / 3)) < 1e-10
    assert result["dataset"]["rows"] == 3


def test_unknown_column_returns_clarification_not_number():
    result = run_analysis(SAMPLE, "What is total profit?")
    assert result["status"] == "needs_clarification"
    assert result["evidence"] is None


def test_empty_or_duplicate_header_input_is_rejected():
    for bad in ("", "sales,sales\n1,2\n"):
        try:
            parse_csv_text(bad)
            assert False, "Expected AppInputError"
        except AppInputError:
            pass


def test_row_and_column_limits_are_enforced():
    too_many_rows = "x\n" + "\n".join(str(i) for i in range(MAX_ROWS + 1))
    try:
        parse_csv_text(too_many_rows)
        assert False, "Expected AppInputError"
    except AppInputError as exc:
        assert "rows" in str(exc)

    too_many_cols = ",".join(f"c{i}" for i in range(MAX_COLUMNS + 1)) + "\n" + ",".join("1" for _ in range(MAX_COLUMNS + 1))
    try:
        parse_csv_text(too_many_cols)
        assert False, "Expected AppInputError"
    except AppInputError as exc:
        assert "columns" in str(exc)



def test_server_preview_returns_cleaning_report_without_profile_examples():
    payload = PreviewRequest(csv_text=" sales , region \n10, East \n20,West\n")

    result = preview(payload)

    assert result["ready"] is True
    assert result["preview"]["source"]["rows"] == 2
    assert result["preview"]["preview_output"]["columns"] == ["sales", "region"]
    assert "example_values" not in result["preview"]["source_profile"]["column_profiles"][0]
    assert result["source_sample"]["records"][0][" sales "] == 10
    assert result["cleaned_sample"]["records"][0]["region"] == "East"


def test_analysis_can_use_explicitly_approved_prepared_dataset():
    text = " sales , region \n10, East \n20, West\n"

    preview_result = preview(PreviewRequest(csv_text=text))
    token = preview_result["session_token"]
    assert approve_session(token, text.encode("utf-8"))
    result = run_analysis(text, "What is the average sales?", prepare=True, session_token=token)

    assert result["status"] == "ok"
    assert result["evidence"]["records"][0]["sales__mean"] == 15
    assert result["preparation"]["provenance"]["source_format"] == "csv"
    assert result["preparation"]["provenance"]["input_rows"] == 2
    assert result["evidence"]["provenance"]["source_name"] == "pasted.csv"


def test_upload_preview_reads_csv_bytes_without_temporary_file():
    upload = UploadFile(filename="sales.csv", file=BytesIO(b"sales,region\n100,East\n200,West\n"))

    result = asyncio.run(preview_upload(upload))

    assert result["ready"] is True
    assert result["preview"]["source"]["name"] == "sales.csv"
    assert result["preview"]["source"]["format"] == "csv"
    assert result["preview"]["source"]["size_bytes"] > 0


def test_upload_analyze_uses_same_preparation_contract():
    payload = b" sales ,region\n10,East\n20,West\n"
    preview_result = asyncio.run(preview_upload(UploadFile(filename="sales.csv", file=BytesIO(payload))))
    token = preview_result["session_token"]
    assert approve_session(token, payload)
    upload = UploadFile(filename="sales.csv", file=BytesIO(payload))

    result = asyncio.run(
        analyze_upload(
            file=upload,
            question="What is the average sales?",
            planner="rules",
            prepare=True,
            session_token=token,
        )
    )

    assert result["status"] == "ok"
    assert result["evidence"]["records"][0]["sales__mean"] == 15
    assert result["preparation"]["provenance"]["source_name"] == "sales.csv"


def test_upload_preview_rejects_unsupported_extension_cleanly():
    upload = UploadFile(filename="payload.exe", file=BytesIO(b"not a dataset"))

    result = asyncio.run(preview_upload(upload))

    assert result["status"] == "invalid_dataset"
    assert result["ready"] is False
    assert "unsupported file type" in result["clarification"].lower()


def test_session_token_returned_in_preview_response():
    """Preview endpoint returns a session token for dataset reuse."""
    result = preview(PreviewRequest(csv_text="a,b\n1,2\n3,4"))

    assert result["ready"] is True
    assert "session_token" in result
    assert result["session_token"] is not None
    assert len(result["session_token"]) == 36  # UUID format


def test_session_token_reuse_in_analysis():
    """Identical dataset with session token reuses prepared data."""
    csv_text = "a,b\n1,2\n3,4"

    # Get a session token from preview
    preview_result = preview(PreviewRequest(csv_text=csv_text))
    token = preview_result["session_token"]

    # Run analysis with the same CSV text and token
    result = run_analysis(csv_text, "What is the average of a?", planner="rules", session_token=token)

    assert result["status"] == "ok"
    assert result["evidence"]["operation"] == "aggregate"


def test_session_token_fails_with_different_content():
    """Session token with different content does not reuse prepared data."""
    csv1 = "a,b\n1,2\n3,4"
    csv2 = "a,b\n5,6\n7,8"

    # Get a session token for csv1
    preview_result = preview(PreviewRequest(csv_text=csv1))
    token = preview_result["session_token"]

    # Try to use token with different content
    result = run_analysis(csv2, "What is the average of a?", planner="rules", session_token=token)

    # Should work but with fresh preparation (not reused)
    assert result["status"] == "ok"


def test_fingerprint_consistency_csv_text():
    """Identical CSV text produces identical fingerprints."""
    csv_text = "a,b,c\n1,2,3\n4,5,6"

    fp1 = _compute_input_fingerprint(csv_text)
    fp2 = _compute_input_fingerprint(csv_text)

    assert fp1 == fp2


def test_fingerprint_difference_csv_content():
    """Different CSV content produces different fingerprints."""
    csv1 = "a,b\n1,2\n3,4"
    csv2 = "a,b\n5,6\n7,8"

    fp1 = _compute_input_fingerprint(csv1)
    fp2 = _compute_input_fingerprint(csv2)

    assert fp1 != fp2


def test_session_upload_preview_returns_token():
    """Upload preview returns a session token."""
    upload = UploadFile(filename="data.csv", file=BytesIO(b"a,b\n1,2\n3,4"))

    result = asyncio.run(preview_upload(upload))

    assert result["ready"] is True
    assert "session_token" in result
    assert result["session_token"] is not None


def test_session_upload_analysis_with_token():
    """Analysis with upload and session token works correctly."""
    csv_content = b"a,b\n10,20\n30,40\n"
    upload = UploadFile(filename="data.csv", file=BytesIO(csv_content))

    # Get preview with token
    preview_result = asyncio.run(preview_upload(upload))
    token = preview_result["session_token"]

    # Approve the exact file bytes, then analyze with the same token.
    assert approve_session(token, csv_content)
    second_upload = UploadFile(filename="data.csv", file=BytesIO(csv_content))
    result = asyncio.run(analyze_upload(
        file=second_upload,
        question="What is the average of a?",
        planner="rules",
        prepare=True,
        session_token=token,
    ))

    assert result["status"] == "ok"
    assert result["evidence"]["operation"] == "aggregate"

# HTTP-level integration tests using FastAPI TestClient
def test_preview_api_returns_session_token():
    """HTTP-level test: /api/preview returns a session token."""
    client = TestClient(app)
    response = client.post("/api/preview", json={"csv_text": "a,b\n1,2\n3,4"})
    assert response.status_code == 200
    result = response.json()
    assert result["ready"] is True
    assert "session_token" in result
    assert result["session_token"] is not None


def test_analyze_api_with_session_token_reuses_prepared():
    client = TestClient(app)
    csv_text = "a,b\\n1,2\\n3,4"
    preview_resp = client.post("/api/preview", json={"csv_text": csv_text})
    token = preview_resp.json()["session_token"]
    approval = client.post("/api/approve", json={"csv_text": csv_text, "session_token": token})
    assert approval.status_code == 200 and approval.json()["approved"] is True
    analyze_resp = client.post("/api/analyze", json={"csv_text": csv_text, "question": "What is the average of a?", "planner": "rules", "prepare": True, "session_token": token})
    assert analyze_resp.status_code == 200
    assert analyze_resp.json()["status"] == "ok"


def test_prepared_analysis_api_rejects_missing_approval_token():
    client = TestClient(app)
    csv_text = "a,b\\n1,2\\n3,4"
    response = client.post("/api/analyze", json={"csv_text": csv_text, "question": "What is the average of a?", "planner": "rules", "prepare": True})
    assert response.status_code == 200
    assert response.json()["status"] == "invalid_dataset"
    assert "approve preparation" in response.json()["clarification"].lower()


def test_preview_upload_api_returns_session_token():
    """HTTP-level test: /api/preview-upload returns a session token."""
    client = TestClient(app)
    files = {"file": ("data.csv", BytesIO(b"a,b\n1,2\n3,4"))}
    response = client.post("/api/preview-upload", files=files)
    assert response.status_code == 200
    result = response.json()
    assert result["ready"] is True
    assert "session_token" in result
    assert result["session_token"] is not None


def test_upload_analyze_api_with_session_token():
    client = TestClient(app)
    payload = b"a,b\\n10,20\\n30,40\\n"
    preview_resp = client.post("/api/preview-upload", files={"file": ("data.csv", BytesIO(payload))})
    token = preview_resp.json()["session_token"]
    approval = client.post("/api/approve-upload", files={"file": ("data.csv", BytesIO(payload))}, data={"session_token": token})
    assert approval.status_code == 200 and approval.json()["approved"] is True
    response = client.post("/api/analyze-upload", files={"file": ("data.csv", BytesIO(payload))}, data={"question": "What is the average of a?", "planner": "rules", "prepare": "true", "session_token": token})
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_mismatched_session_token_does_not_reuse():
    """HTTP-level test: wrong fingerprint with token does not reuse data."""
    client = TestClient(app)

    # Get token for dataset A
    preview_resp = client.post("/api/preview", json={"csv_text": "a,b\n1,2\n3,4"})
    token = preview_resp.json()["session_token"]

    # Try to analyze with different dataset but same token
    analyze_resp = client.post("/api/analyze", json={
        "csv_text": "a,b\n5,6\n7,8",  # Different data
        "question": "What is the average of a?",
        "planner": "rules",
        "prepare": True,
        "session_token": token
    })

    # A mismatched preview token cannot authorize prepared analysis.
    assert analyze_resp.status_code == 200
    assert analyze_resp.json()["status"] == "invalid_dataset"


def test_approval_rejects_a_different_dataset_fingerprint():
    client = TestClient(app)
    preview_resp = client.post("/api/preview", json={"csv_text": "a,b\\n1,2\\n3,4"})
    token = preview_resp.json()["session_token"]
    response = client.post("/api/approve", json={"csv_text": "a,b\\n9,9\\n8,8", "session_token": token})
    assert response.status_code == 409
    assert "different dataset" in response.json()["detail"].lower()


def test_prepared_analysis_rejects_unapproved_preview_token():
    client = TestClient(app)
    csv_text = "a,b\\n1,2\\n3,4"
    preview_resp = client.post("/api/preview", json={"csv_text": csv_text})
    token = preview_resp.json()["session_token"]
    response = client.post("/api/analyze", json={"csv_text": csv_text, "question": "What is the average of a?", "prepare": True, "session_token": token})
    assert response.status_code == 200
    assert response.json()["status"] == "invalid_dataset"
