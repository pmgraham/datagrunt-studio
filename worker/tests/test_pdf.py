"""Tests for PDF extraction (PDFReader/PDFWriter) and AI schema rationalization endpoints."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from datagrunt.rationalization import CallableProvider, ProviderResponse
from fastapi.testclient import TestClient

from studio_worker import pdf_service as pdf_svc
from studio_worker.config import Settings
from studio_worker.main import create_app


def _make_sample_pdf_bytes(lines: list[str]) -> bytes:
    """Build a minimal valid single-page PDF 1.4 with real Helvetica text operators."""
    text_ops = ["BT", "/F1 12 Tf", "72 720 Td", "16 TL"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx == 0:
            text_ops.append(f"({escaped}) Tj")
        else:
            text_ops.append(f"T* ({escaped}) Tj")
    text_ops.append("ET")
    stream_bytes = ("\n".join(text_ops) + "\n").encode("latin-1")

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n"
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\n"
            b"endobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream\nendobj\n"
        ),
    ]

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return buf.getvalue()


@pytest.fixture()
def worker_client(tmp_path: Path) -> TestClient:
    seed_dir = Path(__file__).resolve().parent.parent.parent / "seed"
    settings = Settings(data_dir=tmp_path / "data", seed_dir=seed_dir, worker_token="test-tok")
    app = create_app(settings=settings)
    client = TestClient(app, headers={"X-Worker-Token": "test-tok"})
    yield client
    app.state.session.close()


def test_build_dynamic_schema_validation() -> None:
    model = pdf_svc.build_dynamic_schema(
        "InvoiceLine",
        [
            pdf_svc.SchemaFieldSpec(name="invoice_id", field_type="str", required=True, is_key=True),
            pdf_svc.SchemaFieldSpec(name="amount", field_type="float", required=True),
            pdf_svc.SchemaFieldSpec(name="notes", field_type="str", required=False),
            pdf_svc.SchemaFieldSpec(name="tags", field_type="list_str", required=False),
        ],
    )
    inst = model(invoice_id="INV-1", amount=42.5)
    assert inst.invoice_id == "INV-1"
    assert inst.notes is None

    with pytest.raises(ValueError, match="at least one"):
        pdf_svc.build_dynamic_schema("Empty", [])

    with pytest.raises(ValueError, match="Invalid field name"):
        pdf_svc.build_dynamic_schema("Bad", [pdf_svc.SchemaFieldSpec(name="1bad-name")])

    with pytest.raises(ValueError, match="reserved"):
        pdf_svc.build_dynamic_schema("Bad", [pdf_svc.SchemaFieldSpec(name="class")])

    with pytest.raises(ValueError, match="Duplicate"):
        pdf_svc.build_dynamic_schema(
            "Dup",
            [pdf_svc.SchemaFieldSpec(name="a"), pdf_svc.SchemaFieldSpec(name="a")],
        )

    with pytest.raises(ValueError, match="scalar"):
        pdf_svc.build_dynamic_schema(
            "ListKey",
            [pdf_svc.SchemaFieldSpec(name="tags", field_type="list_str", is_key=True)],
        )


def test_ollama_url_rejects_remote_http() -> None:
    with pytest.raises(ValueError, match="localhost"):
        pdf_svc.build_provider(
            pdf_svc.ProviderSpec(provider="ollama", model="llama3.2", base_url="http://10.0.0.5:11434")
        )

    p = pdf_svc.build_provider(
        pdf_svc.ProviderSpec(provider="ollama", model="llama3.2", base_url="http://127.0.0.1:11434")
    )
    assert p.model_id.startswith("ollama:")


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://user:pass@127.0.0.1:11434",
        "http://@127.0.0.1:11434",
        "https://user@ollama.example.com",
        "http://127.0.0.1:8001/health?",
        "http://127.0.0.1:11434/?foo=bar",
        "https://ollama.example.com/?x=1",
        "http://127.0.0.1:11434/#frag",
        "http://127.0.0.1:11434/#",
        "https://ollama.example.com/#frag",
        "http://ollama.example.com:11434",
        "ftp://127.0.0.1:11434",
        "https://169.254.169.254",
        "https://10.0.0.1",
        "https://172.16.0.1:11434",
        "https://192.168.1.1:11434",
        "https://127.0.0.1:11434",
        "https://[::1]:11434",
        "https://[fe80::1]:11434",
        "https://[fc00::1]:11434",
        "https://0.0.0.0:11434",
        "https://224.0.0.1:11434",
        "https://[::ffff:169.254.169.254]:443",
        "https://100.64.0.1:11434",
    ],
)
def test_ollama_url_hardening_rejects_unsafe_urls(bad_url: str) -> None:
    with pytest.raises(ValueError):
        pdf_svc._normalize_ollama_url(bad_url)


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("http://127.0.0.1:11434", "http://127.0.0.1:11434/v1"),
        ("http://localhost:11434/", "http://localhost:11434/v1"),
        ("http://[::1]:11434/v1", "http://[::1]:11434/v1"),
        ("https://ollama.example.com", "https://ollama.example.com/v1"),
        ("https://93.184.216.34:11434", "https://93.184.216.34:11434/v1"),
    ],
)
def test_ollama_url_hardening_allows_safe_urls(raw_url: str, expected: str) -> None:
    assert pdf_svc._normalize_ollama_url(raw_url) == expected


def test_pdf_extract_inspect_export_and_delete(worker_client: TestClient) -> None:
    pdf_bytes = _make_sample_pdf_bytes(
        [
            "Quarterly Invoice Summary",
            "Invoice Number: INV-2026-0042",
            "Vendor: Acme Widgets LLC",
            "Total Due: $1,250.00",
        ]
    )

    # Reject non-PDF magic bytes
    bad = worker_client.post(
        "/pdf/extract",
        files={"file": ("fake.pdf", b"NOT A PDF", "application/pdf")},
        data={"ocr": "never", "dpi": "150"},
    )
    assert bad.status_code == 400

    resp = worker_client.post(
        "/pdf/extract",
        files={"file": ("invoice_q4.pdf", pdf_bytes, "application/pdf")},
        data={"ocr": "never", "dpi": "150"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    doc = body["document"]
    doc_id = doc["doc_id"]

    assert doc["page_count"] == 1
    assert doc["element_count"] >= 1
    assert "INV-2026-0042" in doc["markdown"]
    assert "INV-2026-0042" in doc["json_text"]
    assert doc["elements_table"].startswith("documents.")

    # Rendered page image preview works
    page_resp = worker_client.get(f"/pdf/{doc_id}/page/1")
    assert page_resp.status_code == 200
    assert page_resp.content.startswith(b"\x89PNG")

    # Exports work across formats
    md_resp = worker_client.get(f"/pdf/{doc_id}/export?format=markdown")
    assert md_resp.status_code == 200
    assert "INV-2026-0042" in md_resp.text

    json_resp = worker_client.get(f"/pdf/{doc_id}/export?format=json")
    assert json_resp.status_code == 200

    bundle_resp = worker_client.get(f"/pdf/{doc_id}/export?format=bundle")
    assert bundle_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(bundle_resp.content)) as zf:
        assert any(name.endswith("manifest.json") for name in zf.namelist())

    # Query the auto-ingested documents.* table via DuckDB SQL
    q_resp = worker_client.post("/query", json={"sql": f"SELECT COUNT(*) AS n FROM {doc['elements_table']}"})
    assert q_resp.status_code == 200
    assert q_resp.json()["statements"][0]["rows"][0][0] >= 1

    # Delete removes PDF and dataset
    del_resp = worker_client.delete(f"/pdf/{doc_id}")
    assert del_resp.status_code == 200
    assert del_resp.json()["documents"] == []
    assert worker_client.get(f"/pdf/{doc_id}").status_code == 404


def test_pdf_rationalize_end_to_end_with_callable_provider(
    worker_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_bytes = _make_sample_pdf_bytes(
        [
            "Invoice INV-9001",
            "Vendor: Northwind Supply",
            "Amount: 450.00",
        ]
    )
    up = worker_client.post(
        "/pdf/extract",
        files={"file": ("northwind.pdf", pdf_bytes, "application/pdf")},
        data={"ocr": "never", "dpi": "150"},
    )
    assert up.status_code == 200
    doc_detail = up.json()["document"]
    doc_id = doc_detail["doc_id"]
    first_el_id = doc_detail["elements"][0]["element_id"]

    def fake_model(request):
        return ProviderResponse(
            content={
                "records": [
                    {
                        "record": {
                            "invoice_number": "INV-9001",
                            "vendor": "Northwind Supply",
                            "amount": 450.0,
                        },
                        "source_element_ids": [first_el_id],
                        "grounding_quotes": ["Invoice INV-9001", "Vendor: Northwind Supply"],
                    }
                ]
            },
            raw_text="{}",
            finish="complete",
            input_tokens=120,
            output_tokens=45,
        )

    monkeypatch.setattr(
        pdf_svc,
        "build_provider",
        lambda spec: CallableProvider(f"test:{spec.model or 'mock'}", fake_model, family="test"),
    )

    rat = worker_client.post(
        f"/pdf/{doc_id}/rationalize",
        json={
            "schema_name": "InvoiceSummary",
            "prompt": "Extract invoice number, vendor, and amount.",
            "provider": "gemini",
            "model": "gemini-2.5-flash",
            "multimodal": False,
            "table_name": "northwind_invoices",
            "fields": [
                {"name": "invoice_number", "field_type": "str", "required": True, "is_key": True},
                {"name": "vendor", "field_type": "str", "required": True, "is_key": False},
                {"name": "amount", "field_type": "float", "required": True, "is_key": False},
            ],
        },
    )
    assert rat.status_code == 200, rat.text
    payload = rat.json()
    res = payload["result"]
    assert res["record_count"] == 1
    assert res["items"][0]["record"]["invoice_number"] == "INV-9001"
    assert res["items"][0]["record"]["amount"] == 450.0
    assert payload["dataset"]["short_table"] == "rationalized.northwind_invoices"

    # Verify rationalized table is immediately queryable in DuckDB!
    q = worker_client.post("/query", json={"sql": "SELECT invoice_number, amount FROM rationalized.northwind_invoices"})
    assert q.status_code == 200
    assert q.json()["statements"][0]["rows"] == [["INV-9001", 450.0]]


def test_pdf_embedded_images_and_page_images_export(worker_client: TestClient) -> None:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (200, 120), color=(16, 185, 129)).save(buf, "PDF", resolution=150.0)
    resp = worker_client.post(
        "/pdf/extract",
        files={"file": ("diagram.pdf", buf.getvalue(), "application/pdf")},
        data={"ocr": "never", "dpi": "150"},
    )
    assert resp.status_code == 200, resp.text
    doc = resp.json()["document"]
    doc_id = doc["doc_id"]

    assert doc["figure_count"] >= 1
    fig_name = doc["figures"][0]["filename"]
    assert fig_name.endswith(".png")

    fig_resp = worker_client.get(f"/pdf/{doc_id}/figure/{fig_name}")
    assert fig_resp.status_code == 200
    assert fig_resp.content.startswith(b"\x89PNG")

    page_zip = worker_client.get(f"/pdf/{doc_id}/export?format=page_images")
    assert page_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(page_zip.content)) as zf:
        assert "page_0001.png" in zf.namelist()

    img_zip = worker_client.get(f"/pdf/{doc_id}/export?format=images")
    assert img_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(img_zip.content)) as zf:
        assert fig_name in zf.namelist()


def test_default_gemini_model_is_helium() -> None:
    assert pdf_svc._DEFAULT_MODELS["gemini"] == "gemini-helium"
    p = pdf_svc.build_provider(pdf_svc.ProviderSpec(provider="gemini", api_key="test-key"))
    assert p.model_id == "gemini:gemini-helium"
