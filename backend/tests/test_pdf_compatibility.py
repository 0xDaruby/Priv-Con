"""Generator-neutral PDF compatibility and active-content regression checks."""

from io import BytesIO
from pathlib import Path
from time import monotonic, sleep

import pymupdf
import pytest
from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NullObject,
    TextStringObject,
)

from app.config import settings
from app.core.exceptions import ValidationError
from app.core.validators import (
    _contains_dangerous_pdf_action,
    _validate_pdf_name_tree,
    validate_pdf_structure,
)
from app.main import app
from app.services.job_service import job_manager


def _pdf_bytes(tree: object, name: str = "/JavaScript") -> bytes:
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=200)
        page.insert_text((24, 48), "Generator compatibility sample")
        source = document.tobytes()
    writer = PdfWriter(clone_from=BytesIO(source))
    try:
        writer.root_object[NameObject("/Names")] = DictionaryObject(
            {NameObject(name): tree}
        )
        output = BytesIO()
        writer.write(output)
        return output.getvalue()
    finally:
        writer.close()


@pytest.mark.parametrize("name", ["/JavaScript", "/EmbeddedFiles"])
@pytest.mark.parametrize(
    "tree",
    [
        NullObject(),
        DictionaryObject(),
        DictionaryObject({NameObject("/Names"): ArrayObject()}),
        DictionaryObject(
            {
                NameObject("/Kids"): ArrayObject(
                    [
                        DictionaryObject({NameObject("/Names"): ArrayObject()}),
                    ]
                )
            }
        ),
    ],
)
def test_empty_optional_name_trees_are_accepted(tmp_path: Path, name, tree):
    source = tmp_path / "generated.pdf"
    source.write_bytes(_pdf_bytes(tree, name))
    assert validate_pdf_structure(source) == 1


@pytest.mark.parametrize("name", ["/JavaScript", "/EmbeddedFiles"])
@pytest.mark.parametrize("nested", [False, True])
def test_nonempty_name_trees_stay_blocked(tmp_path: Path, name, nested):
    tree = DictionaryObject(
        {
            NameObject("/Names"): ArrayObject(
                [
                    TextStringObject("entry"),
                    NullObject(),
                ]
            )
        }
    )
    if nested:
        tree = DictionaryObject({NameObject("/Kids"): ArrayObject([tree])})
    source = tmp_path / "generated.pdf"
    source.write_bytes(_pdf_bytes(tree, name))
    with pytest.raises(ValidationError) as caught:
        validate_pdf_structure(source)
    assert caught.value.code == "unsafe_document_content"


def test_action_inspection_limit_is_reported_as_a_limit():
    with pytest.raises(ValidationError) as caught:
        _contains_dangerous_pdf_action({"/Fields": [{"/V": "text"}]}, max_nodes=1)
    assert caught.value.code == "inspection_limit_exceeded"


@pytest.mark.parametrize(
    "tree", [42, "invalid", {"/Names": "invalid"}, {"/Kids": 42}, {"/JS": "invalid"}]
)
def test_malformed_optional_name_trees_are_rejected(tree):
    with pytest.raises(ValidationError) as caught:
        _validate_pdf_name_tree(tree)
    assert caught.value.code == "corrupted_file"


def test_cyclic_name_tree_is_rejected_without_hanging():
    tree = {"/Kids": []}
    tree["/Kids"].append(tree)
    with pytest.raises(ValidationError) as caught:
        _validate_pdf_name_tree(tree)
    assert caught.value.code == "corrupted_file"


def test_wide_empty_name_tree_reports_inspection_limit():
    with pytest.raises(ValidationError) as caught:
        _validate_pdf_name_tree({"/Kids": [{} for _ in range(1_001)]})
    assert caught.value.code == "inspection_limit_exceeded"


@pytest.fixture()
def compatibility_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    uploads = tmp_path / "uploads"
    outputs = tmp_path / "outputs"
    uploads.mkdir()
    outputs.mkdir()
    monkeypatch.setattr(settings, "upload_temp_dir", uploads)
    monkeypatch.setattr(settings, "output_temp_dir", outputs)
    monkeypatch.setattr(settings, "cleanup_mode", "immediate")
    with TestClient(app) as client:
        yield client
    assert job_manager.wait_for_idle()
    assert not list(uploads.iterdir())
    assert not list(outputs.iterdir())


@pytest.mark.parametrize("mode", ["editable", "preserve_appearance"])
@pytest.mark.parametrize("async_job", [False, True])
def test_pdf_to_word_converts_empty_name_trees(compatibility_client, mode, async_job):
    client = compatibility_client
    source = _pdf_bytes(DictionaryObject({NameObject("/Names"): ArrayObject()}))
    route = "/api/jobs/pdf-to-docx" if async_job else "/api/convert/pdf-to-docx"
    response = client.post(
        route, files={"file": ("generated.pdf", source)}, data={"mode": mode}
    )
    if async_job:
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        deadline = monotonic() + 15
        while monotonic() < deadline:
            status = client.get(f"/api/jobs/{job_id}").json()
            assert status["status"] not in {"failed", "cancelled"}, status
            if status["status"] == "succeeded":
                break
            sleep(0.02)
        else:
            pytest.fail("PDF to Word job did not finish")
        response = client.get(f"/api/jobs/{job_id}/result")
    assert response.status_code == 200
    if async_job:
        assert "wordprocessingml.document" in status["result_content_type"]
    else:
        assert "wordprocessingml.document" in response.headers["content-type"]
    result = Document(BytesIO(response.content))
    if mode == "editable":
        assert "Generator compatibility sample" in "\n".join(
            p.text for p in result.paragraphs
        )
    else:
        assert len(result.inline_shapes) == 1
