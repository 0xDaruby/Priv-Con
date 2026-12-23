"""Opaque C2PA manifests are omitted before document processing."""

import time
from io import BytesIO
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    TextStringObject,
)

from app.config import settings
from app.core.exceptions import ConversionError, ValidationError
from app.core.pdf_provenance import c2pa_payload_objects
from app.core.progress import JobCancelled
from app.core.validators import validate_pdf_structure
from app.main import app
from app.services import pdf_input_service
from app.services.job_service import job_manager
from app.services.pdf_input_service import validated_pdf_input

PAYLOAD = b"opaque-provenance-marker-never-send-to-renderer"


def _pdf_bytes(variant: str = "manifest") -> bytes:
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=200)
        page.insert_text((20, 40), "Ordinary report content")
        source = document.tobytes()
    writer = PdfWriter(clone_from=BytesIO(source))
    stream = DecodedStreamObject()
    stream.set_data(PAYLOAD)
    stream[NameObject("/Type")] = NameObject("/EmbeddedFile")
    stream[NameObject("/Subtype")] = NameObject("/application/c2pa")
    stream_ref = writer._add_object(stream)
    spec = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Filespec"),
            NameObject("/AFRelationship"): NameObject("/C2PA_Manifest"),
            NameObject("/Subtype"): TextStringObject("application/c2pa"),
            NameObject("/F"): TextStringObject("provenance.c2pa"),
            NameObject("/UF"): TextStringObject("provenance.c2pa"),
            NameObject("/EF"): DictionaryObject({NameObject("/F"): stream_ref}),
        }
    )
    spec_ref = writer._add_object(spec)
    writer.root_object[NameObject("/Names")] = DictionaryObject(
        {
            NameObject("/EmbeddedFiles"): DictionaryObject(
                {
                    NameObject("/Names"): ArrayObject(
                        [TextStringObject("manifest"), spec_ref]
                    )
                }
            )
        }
    )
    writer.root_object[NameObject("/AF")] = ArrayObject([spec_ref])
    if variant == "ordinary":
        writer.root_object.pop("/Names")
        writer.root_object.pop("/AF")
    elif variant == "many_leaves":
        tree = writer.root_object["/Names"]["/EmbeddedFiles"]
        tree.pop("/Names")
        tree[NameObject("/Kids")] = ArrayObject(
            [
                DictionaryObject(
                    {
                        NameObject("/Names"): ArrayObject(
                            [
                                item
                                for index in range(251)
                                for item in (
                                    TextStringObject(f"{leaf}-{index:03}"),
                                    spec_ref,
                                )
                            ]
                        )
                    }
                )
                for leaf in range(2)
            ]
        )
    elif variant == "attachment":
        spec[NameObject("/AFRelationship")] = NameObject("/Data")
    elif variant == "wrong_mime":
        stream[NameObject("/Subtype")] = NameObject("/application/octet-stream")
    elif variant == "extra_file":
        spec[NameObject("/RF")] = DictionaryObject()
    elif variant == "script":
        writer.add_js("void(0)")
    elif variant == "spec_action":
        spec[NameObject("/A")] = DictionaryObject(
            {NameObject("/S"): NameObject("/Launch")}
        )
    elif variant == "alias_stream":
        writer.pages[0][NameObject("/PrivatePayload")] = stream_ref
    elif variant == "alias_filespec":
        writer.pages[0][NameObject("/PrivatePayload")] = spec_ref
    elif variant == "unsigned_field":
        writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
            {
                NameObject("/Fields"): ArrayObject(
                    [
                        writer._add_object(
                            DictionaryObject(
                                {
                                    NameObject("/FT"): NameObject("/Sig"),
                                }
                            )
                        )
                    ]
                )
            }
        )
    elif variant == "signed":
        writer.root_object[NameObject("/Perms")] = DictionaryObject(
            {
                NameObject("/DocMDP"): writer._add_object(
                    DictionaryObject(
                        {
                            NameObject("/Type"): NameObject("/Sig"),
                        }
                    )
                )
            }
        )
    result = BytesIO()
    writer.write(result)
    writer.close()
    return result.getvalue()


@pytest.fixture()
def conversion_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    uploads = tmp_path / "uploads"
    outputs = tmp_path / "outputs"
    uploads.mkdir()
    outputs.mkdir()
    monkeypatch.setattr(settings, "upload_temp_dir", uploads)
    monkeypatch.setattr(settings, "output_temp_dir", outputs)
    monkeypatch.setattr(settings, "cleanup_mode", "immediate")
    return uploads, outputs


def test_manifest_inspection_budget_is_shared_across_leaves(tmp_path):
    source = tmp_path / "many.pdf"
    source.write_bytes(_pdf_bytes("many_leaves"))
    with pytest.raises(ValidationError) as failure:
        validate_pdf_structure(source, allow_provenance=True)
    assert failure.value.code == "inspection_limit_exceeded"


@pytest.mark.parametrize("variant", ["manifest", "unsigned_field"])
def test_prepared_copy_omits_manifest_and_preserves_content(conversion_paths, variant):
    uploads, outputs = conversion_paths
    source = uploads / "source.pdf"
    original = _pdf_bytes(variant)
    source.write_bytes(original)
    with pytest.raises(ValidationError):
        validate_pdf_structure(source)

    with validated_pdf_input(source) as prepared:
        assert prepared != source
        assert prepared.is_file()
        assert PAYLOAD not in prepared.read_bytes()
        assert validate_pdf_structure(prepared) == 1
        with PdfReader(prepared) as reader:
            assert "Ordinary report content" in reader.pages[0].extract_text()
            assert "/AF" not in reader.trailer["/Root"]

    assert source.read_bytes() == original
    assert list(outputs.iterdir()) == []


@pytest.mark.parametrize(
    "variant",
    [
        "attachment",
        "wrong_mime",
        "extra_file",
        "script",
        "spec_action",
        "alias_stream",
        "alias_filespec",
        "signed",
    ],
)
def test_manifest_support_preserves_security_rejections(conversion_paths, variant):
    uploads, outputs = conversion_paths
    source = uploads / "source.pdf"
    source.write_bytes(_pdf_bytes(variant))
    with pytest.raises(ValidationError) as failure, validated_pdf_input(source):
        pytest.fail("Unsafe PDF reached conversion")
    assert failure.value.code == (
        "signed_pdf_not_supported" if variant == "signed" else "unsafe_document_content"
    )
    assert list(outputs.iterdir()) == []


def test_ordinary_input_and_consumer_errors_are_preserved(conversion_paths):
    uploads, outputs = conversion_paths
    source = uploads / "source.pdf"
    source.write_bytes(_pdf_bytes("ordinary"))
    with (
        pytest.raises(RuntimeError, match="consumer"),
        validated_pdf_input(source) as prepared,
    ):
        assert prepared == source
        raise RuntimeError("consumer")
    assert list(outputs.iterdir()) == []


def test_prepared_copy_is_cleaned_on_consumer_error(conversion_paths):
    uploads, outputs = conversion_paths
    source = uploads / "source.pdf"
    source.write_bytes(_pdf_bytes())
    with pytest.raises(RuntimeError, match="consumer"), validated_pdf_input(source):
        raise RuntimeError("consumer")
    assert list(outputs.iterdir()) == []


def test_preparation_honors_cancellation(conversion_paths):
    uploads, outputs = conversion_paths
    source = uploads / "source.pdf"
    source.write_bytes(_pdf_bytes())

    def cancel():
        raise JobCancelled()

    with (
        pytest.raises(JobCancelled),
        validated_pdf_input(source, cancellation_check=cancel),
    ):
        pytest.fail("Cancelled PDF reached conversion")
    assert list(outputs.iterdir()) == []


def test_manifest_metadata_width_is_bounded(conversion_paths):
    uploads, _ = conversion_paths
    source = uploads / "source.pdf"
    source.write_bytes(_pdf_bytes())
    with PdfReader(source) as reader:
        spec = reader.trailer["/Root"]["/AF"][0].get_object()
        stream = spec["/EF"]["/F"].get_object()
        stream[NameObject("/DecodeParms")] = ArrayObject([DictionaryObject()] * 100)
        with pytest.raises(ValidationError) as failure:
            c2pa_payload_objects(spec)
    assert failure.value.code == "inspection_limit_exceeded"


def test_remaining_graph_width_is_bounded(conversion_paths, monkeypatch):
    uploads, outputs = conversion_paths
    source = uploads / "source.pdf"
    source.write_bytes(_pdf_bytes())
    monkeypatch.setattr(pdf_input_service, "_MAX_GRAPH_NODES", 15)
    with pytest.raises(ValidationError) as failure, validated_pdf_input(source):
        pytest.fail("Oversized graph reached conversion")
    assert failure.value.code == "inspection_limit_exceeded"
    assert list(outputs.iterdir()) == []


def test_write_failure_cleans_conversion_directory(conversion_paths, monkeypatch):
    uploads, outputs = conversion_paths
    source = uploads / "source.pdf"
    source.write_bytes(_pdf_bytes())

    def fail_write(*args, **kwargs):
        raise OSError("simulated local storage failure")

    monkeypatch.setattr(pdf_input_service, "private_binary_writer", fail_write)
    with pytest.raises(ConversionError) as failure, validated_pdf_input(source):
        pytest.fail("Unwritten PDF reached conversion")
    assert failure.value.code == "file_processing_failed"
    assert list(outputs.iterdir()) == []


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    ("tool", "options"),
    [
        ("rotate", {"angle": "90"}),
        ("pdf-to-word", {"mode": "editable"}),
        ("pdf-to-word", {"mode": "preserve_appearance"}),
    ],
)
def test_public_routes_process_pdf_with_provenance_locally(
    conversion_paths, asynchronous, tool, options
):
    uploads, outputs = conversion_paths
    endpoint = (
        f"/api/jobs/{'pdf-rotate' if tool == 'rotate' else 'pdf-to-docx'}"
        if asynchronous
        else ("/api/pdf/rotate" if tool == "rotate" else "/api/convert/pdf-to-docx")
    )
    with TestClient(app) as client:
        response = client.post(
            endpoint,
            files={"file": ("report.pdf", _pdf_bytes(), "application/pdf")},
            data=options,
        )
        if asynchronous:
            assert response.status_code == 202, response.text
            job_id = response.json()["job_id"]
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                snapshot = client.get(f"/api/jobs/{job_id}").json()
                if snapshot["status"] in {"succeeded", "failed", "cancelled"}:
                    break
                time.sleep(0.01)
            assert snapshot["status"] == "succeeded", snapshot
            response = client.get(f"/api/jobs/{job_id}/result")
        assert response.status_code == 200, response.text[:500]
        assert PAYLOAD not in response.content
    assert job_manager.wait_for_idle(timeout=10)
    assert list(uploads.iterdir()) == []
    assert list(outputs.iterdir()) == []
