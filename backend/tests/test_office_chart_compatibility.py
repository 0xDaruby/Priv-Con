"""Conversion copies accept cached Office charts without opening embedded files."""

from io import BytesIO
from pathlib import Path
from urllib.parse import quote
from zipfile import ZipFile

import pytest

from app.config import settings
from app.core import pptx_chart_data
from app.core.exceptions import ValidationError
from app.core.validators import validate_office_structure
from app.services.libreoffice_service import validated_office_input

OFFICE_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CHART_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
PACKAGE_PARTS = {
    "docx": ("word", "word/document.xml", "document"),
    "pptx": ("ppt", "ppt/presentation.xml", "presentation"),
    "xlsx": ("xl", "xl/workbook.xml", "workbook"),
}


def _chart_package(
    tool_key: str,
    *,
    workbook_name: str = "chart-data.xlsx",
    chart_name: str = "chart1.xml",
    variant: str = "cached",
) -> tuple[bytes, str, str]:
    prefix, primary_part, root_tag = PACKAGE_PARTS[tool_key]
    workbook = f"{prefix}/embeddings/{workbook_name}"
    chart = f"{prefix}/charts/{chart_name}"
    chart_rels = f"{prefix}/charts/_rels/{chart_name}.rels"
    cache = (
        '<c:numCache><c:ptCount val="1"/>'
        '<c:pt idx="0"><c:v>7</c:v></c:pt></c:numCache>'
    )
    if variant == "missing_cache":
        cache = ""
    update = '<c:autoUpdate val="1"/>' if variant == "refresh" else ""
    relation_type = "oleObject" if variant == "ole" else "package"
    chart_namespace = "urn:unrecognized-chart" if variant == "namespace" else CHART_NS
    chart_xml = (
        f'<c:chartSpace xmlns:c="{chart_namespace}" xmlns:r="{OFFICE_NS}">'
        '<c:chart><c:plotArea><c:barChart><c:ser><c:val>'
        f'<c:numRef><c:f>Sheet1!$A$1</c:f>{cache}</c:numRef>'
        '</c:val></c:ser></c:barChart></c:plotArea></c:chart>'
        f'<c:externalData r:id="rId1">{update}</c:externalData></c:chartSpace>'
    )
    if variant == "wrong_prefix":
        other_prefix = "ppt" if prefix != "ppt" else "word"
        chart = chart.replace(prefix + "/", other_prefix + "/", 1)
        chart_rels = chart_rels.replace(prefix + "/", other_prefix + "/", 1)
        target = f"/{prefix}/embeddings/{quote(workbook_name)}"
    else:
        target = f"../embeddings/{quote(workbook_name)}"
    relation_namespace = "urn:unrecognized-package" if variant == "rel_namespace" else PACKAGE_NS
    members = {
        "[Content_Types].xml": b"<Types/>",
        "_rels/.rels": b"<Relationships/>",
        primary_part: f"<{root_tag}/>",
        workbook: b"synthetic workbook bytes must never reach the renderer",
        chart: chart_xml,
        chart_rels: (
            f'<Relationships xmlns="{relation_namespace}"><Relationship Id="rId1" '
            f'Type="{OFFICE_NS}/{relation_type}" Target="{target}"/></Relationships>'
        ),
    }
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return output.getvalue(), workbook, chart


@pytest.mark.parametrize("tool_key", ["docx", "pptx", "xlsx"])
@pytest.mark.parametrize(
    ("workbook_name", "chart_name"),
    [
        ("chart-data.xlsx", "chart1.xml"),
        ("données-数据.xlsx", "chart1.xml"),
        ("chart-data.xlsx", "graphique-é-图.xml"),
    ],
)
def test_cached_office_chart_conversion_copies_support_unicode_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_key: str,
    workbook_name: str,
    chart_name: str,
) -> None:
    source = tmp_path / f"source.{tool_key}"
    contents, workbook, chart = _chart_package(
        tool_key, workbook_name=workbook_name, chart_name=chart_name
    )
    source.write_bytes(contents)
    monkeypatch.setattr(settings, "upload_temp_dir", tmp_path)

    with validated_office_input(source, tool_key) as prepared:
        assert prepared != source
        assert prepared.suffix == source.suffix
        validate_office_structure(prepared, tool_key)
        with ZipFile(prepared) as archive:
            assert workbook not in archive.namelist()
            assert b"externalData" not in archive.read(chart)
            assert b"<c:v>7</c:v>" in archive.read(chart)

    assert not prepared.exists()
    assert source.read_bytes() == contents


@pytest.mark.parametrize("tool_key", ["docx", "xlsx"])
@pytest.mark.parametrize(
    "variant",
    ["ole", "missing_cache", "refresh", "namespace", "rel_namespace", "wrong_prefix"],
)
def test_other_office_chart_formats_preserve_rejection_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_key: str,
    variant: str,
) -> None:
    source = tmp_path / f"source.{tool_key}"
    contents, _, _ = _chart_package(tool_key, variant=variant)
    source.write_bytes(contents)
    monkeypatch.setattr(settings, "upload_temp_dir", tmp_path)

    with (
        pytest.raises(ValidationError) as failure,
        validated_office_input(source, tool_key),
    ):
        pytest.fail("Unsafe chart package reached the renderer")

    assert failure.value.code == "unsafe_document_content"
    assert list(tmp_path.iterdir()) == [source]
    assert source.read_bytes() == contents


def test_unicode_chart_metadata_remains_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.docx"
    contents, _, chart = _chart_package("docx", chart_name="graphique-é.xml")
    source.write_bytes(contents)
    with ZipFile(source) as archive:
        chart_size = archive.getinfo(chart).file_size
    monkeypatch.setattr(pptx_chart_data, "_MAX_METADATA_PART_BYTES", chart_size - 1)
    monkeypatch.setattr(settings, "upload_temp_dir", tmp_path)

    with (
        pytest.raises(ValidationError) as failure,
        validated_office_input(source, "docx"),
    ):
        pytest.fail("Oversized chart metadata reached the renderer")

    assert failure.value.code == "oversized_file"
    assert list(tmp_path.iterdir()) == [source]
