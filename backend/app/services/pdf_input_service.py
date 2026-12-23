"""Prepare bounded PDF conversion copies with opaque provenance omitted."""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NullObject

from app.config import settings
from app.core.exceptions import ConversionError, PrivConError, ValidationError
from app.core.file_utils import (
    ensure_private_directory,
    new_job_id,
    output_dir_for_job,
    private_binary_writer,
)
from app.core.pdf_provenance import c2pa_payload_objects
from app.core.progress import CancellationCheck, JobCancelled
from app.core.validators import validate_pdf_structure
from app.services.cleanup_service import cleanup_now, mark_active_paths
from app.services.pdf_rotate_service import _reject_signatures

_MAX_GRAPH_NODES = 100_000


def _resolve(value: object) -> object:
    getter = getattr(value, "get_object", None)
    return getter() if callable(getter) else value


def _manifest_objects(
    root: DictionaryObject, check: Callable[[], None]
) -> list[object]:
    removed: list[object] = []
    associated = _resolve(root.get("/AF"))
    if associated is not None and not isinstance(associated, NullObject):
        if not isinstance(associated, ArrayObject):
            raise ValidationError(
                "unsafe_document_content", "Invalid PDF associated files."
            )
        if len(associated) > 1000:
            raise ValidationError(
                "inspection_limit_exceeded",
                "PDF associated file metadata is too large.",
            )
        for spec in associated:
            check()
            removed.extend(c2pa_payload_objects(spec))
    names = _resolve(root.get("/Names"))
    tree = _resolve(names.get("/EmbeddedFiles")) if isinstance(names, dict) else None
    pending = [tree]
    visited: set[int] = set()
    while pending:
        check()
        node = _resolve(pending.pop())
        if node is None or isinstance(node, NullObject):
            continue
        if not isinstance(node, DictionaryObject) or id(node) in visited:
            raise ValidationError(
                "unsafe_document_content", "Invalid PDF attachment tree."
            )
        visited.add(id(node))
        if len(visited) > 1000:
            raise ValidationError(
                "unsafe_document_content", "PDF attachment tree is too large."
            )
        entries = _resolve(node.get("/Names"))
        if entries:
            if not isinstance(entries, ArrayObject) or len(entries) % 2:
                raise ValidationError(
                    "unsafe_document_content", "Invalid PDF attachment tree."
                )
            if len(entries) > 2000 or len(removed) + len(entries) > _MAX_GRAPH_NODES:
                raise ValidationError(
                    "inspection_limit_exceeded", "PDF attachment metadata is too large."
                )
            for index in range(1, len(entries), 2):
                check()
                removed.extend(c2pa_payload_objects(entries[index]))
        children = _resolve(node.get("/Kids"))
        if children:
            if not isinstance(children, ArrayObject):
                raise ValidationError(
                    "unsafe_document_content", "Invalid PDF attachment tree."
                )
            if len(pending) + len(visited) + len(children) > 1000:
                raise ValidationError(
                    "inspection_limit_exceeded", "PDF attachment tree is too large."
                )
            pending.extend(children)
        if len(pending) + len(visited) + len(removed) > _MAX_GRAPH_NODES:
            raise ValidationError(
                "unsafe_document_content", "PDF attachment tree is too large."
            )
    return removed


def _check_detached_graph(
    value: object, removed: list[object], check: Callable[[], None]
) -> None:
    forbidden = {id(item) for item in removed}
    pending = [value]
    visited: set[int] = set()
    while pending:
        check()
        node = _resolve(pending.pop())
        if node is None:
            continue
        if id(node) in forbidden:
            raise ValidationError(
                "unsafe_document_content", "PDF provenance has shared references."
            )
        if id(node) in visited:
            continue
        visited.add(id(node))
        if len(visited) + len(pending) > _MAX_GRAPH_NODES:
            raise ValidationError(
                "inspection_limit_exceeded", "PDF metadata is too large to inspect."
            )
        if isinstance(node, (DictionaryObject, ArrayObject)) and (
            len(visited) + len(pending) + len(node) > _MAX_GRAPH_NODES
        ):
            raise ValidationError(
                "inspection_limit_exceeded", "PDF metadata is too large to inspect."
            )
        if isinstance(node, DictionaryObject):
            if (
                "/EF" in node
                or "/AF" in node
                or _resolve(node.get("/Type")) == "/EmbeddedFile"
            ):
                raise ValidationError(
                    "unsafe_document_content",
                    "PDF contains additional embedded content.",
                )
            pending.extend(node.values())
        elif isinstance(node, ArrayObject):
            pending.extend(node)


class _BoundedWriter:
    def __init__(self, stream: BinaryIO, check: Callable[[], None]) -> None:
        self.stream = stream
        self.check = check

    def write(self, data: bytes) -> int:
        self.check()
        if self.stream.tell() + len(data) > settings.max_output_size_mb * 1024 * 1024:
            raise ValidationError(
                "output_too_large", "The prepared PDF exceeds the output size limit."
            )
        return self.stream.write(data)

    def tell(self) -> int:
        return self.stream.tell()

    def flush(self) -> None:
        self.stream.flush()


@contextmanager
def validated_pdf_input(
    path: Path, *, cancellation_check: CancellationCheck | None = None
) -> Iterator[Path]:
    """Yield validated input, omitting static C2PA manifests from a private copy."""
    deadline = time.monotonic() + settings.conversion_timeout_seconds
    directory: Path | None = None
    reader = writer = None

    def check() -> None:
        if cancellation_check:
            cancellation_check()
        if time.monotonic() >= deadline:
            raise ConversionError(
                "conversion_timeout", "Preparing the PDF exceeded the time limit."
            )

    prepared = path
    try:
        try:
            check()
            validate_pdf_structure(path, allow_provenance=True)
            check()
            reader = PdfReader(str(path), strict=True)
            root = reader.trailer["/Root"]
            removed = _manifest_objects(root, check)
            if removed:
                try:
                    _reject_signatures(reader)
                except ValidationError as exc:
                    if exc.code == "signed_pdf_not_supported":
                        raise ValidationError(
                            exc.code,
                            "This signed PDF cannot be rewritten to omit provenance metadata.",
                        ) from exc
                    raise
                root.pop("/AF", None)
                names = _resolve(root.get("/Names"))
                if isinstance(names, DictionaryObject):
                    names.pop("/EmbeddedFiles", None)
                _check_detached_graph(reader.trailer, removed, check)
                check()
                writer = PdfWriter(clone_from=reader)
                check()
                directory = output_dir_for_job(settings.output_temp_dir, new_job_id())
                ensure_private_directory(directory)
                mark_active_paths([directory])
                prepared = directory / "prepared.pdf"
                with private_binary_writer(prepared) as stream:
                    writer.write(_BoundedWriter(stream, check))
                check()
                validate_pdf_structure(prepared)
                with PdfReader(str(prepared), strict=True) as result:
                    _check_detached_graph(result.trailer, [], check)
                    if len(result.pages) != len(reader.pages):
                        raise ConversionError(
                            "conversion_failed",
                            "The prepared PDF could not be verified.",
                        )
                check()
        except (PrivConError, JobCancelled):
            raise
        except OSError as exc:
            raise ConversionError(
                "file_processing_failed",
                "PrivCon could not prepare a temporary PDF copy.",
            ) from exc
        except Exception as exc:
            raise ValidationError(
                "corrupted_file", "The PDF could not be prepared safely."
            ) from exc
        finally:
            if reader is not None:
                reader.close()
            if writer is not None:
                writer.close()
        yield prepared
    finally:
        if directory is not None:
            cleanup_now([directory])
