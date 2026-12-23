"""Recognize static C2PA attachment metadata solely for local omission."""

from typing import NoReturn

from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NullObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)

from app.core.exceptions import ValidationError

_STATIC_METADATA_KEYS = {
    "/Size",
    "/CreationDate",
    "/ModDate",
    "/CheckSum",
    "/Predictor",
    "/Colors",
    "/BitsPerComponent",
    "/Columns",
    "/EarlyChange",
    "/K",
    "/EndOfLine",
    "/EncodedByteAlign",
    "/Rows",
    "/EndOfBlock",
    "/BlackIs1",
    "/DamagedRowsBeforeError",
}


def _reject() -> NoReturn:
    raise ValidationError(
        "unsafe_document_content",
        "PrivCon cannot safely omit this PDF attachment metadata.",
    )


def _resolve(value: object) -> object:
    try:
        getter = getattr(value, "get_object", None)
        return getter() if callable(getter) else value
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError) as exc:
        raise ValidationError(
            "unsafe_document_content", "The PDF attachment metadata is invalid."
        ) from exc


def c2pa_payload_objects(value: object) -> tuple[object, ...]:
    """Validate a static manifest filespec without decoding or verifying its bytes."""
    spec = _resolve(value)
    if (
        not isinstance(spec, DictionaryObject)
        or isinstance(spec, StreamObject)
        or len(spec) > 7
        or set(spec)
        - {"/Type", "/AFRelationship", "/F", "/UF", "/Desc", "/EF", "/Subtype"}
        or _resolve(spec.get("/Type")) != "/Filespec"
        or _resolve(spec.get("/AFRelationship")) != "/C2PA_Manifest"
    ):
        _reject()
    if "/Subtype" in spec and (
        not isinstance(_resolve(spec["/Subtype"]), TextStringObject)
        or _resolve(spec["/Subtype"]) != "application/c2pa"
    ):
        _reject()
    for key in ("/F", "/UF", "/Desc"):
        if key in spec and not isinstance(
            _resolve(spec.get(key)), (TextStringObject, ByteStringObject)
        ):
            _reject()

    embedded = _resolve(spec.get("/EF"))
    if (
        not isinstance(embedded, DictionaryObject)
        or isinstance(embedded, StreamObject)
        or not embedded
        or len(embedded) > 2
        or set(embedded) - {"/F", "/UF"}
    ):
        _reject()
    objects: list[object] = [spec, embedded]
    for stream_ref in embedded.values():
        stream = _resolve(stream_ref)
        if (
            not isinstance(stream, StreamObject)
            or len(stream) > 7
            or _resolve(stream.get("/Type")) != "/EmbeddedFile"
            or _resolve(stream.get("/Subtype")) != "/application/c2pa"
            or set(stream)
            - {"/Type", "/Subtype", "/Length", "/Filter", "/DecodeParms", "/Params"}
        ):
            _reject()
        objects.append(stream)
        # Only static PDF metadata may accompany the opaque stream. Traversing
        # dictionary values never calls get_data() or interprets the manifest.
        pending = list(stream.values())
        seen: set[int] = set()
        visited_count = 0
        while pending:
            visited_count += 1
            if visited_count + len(pending) > 64:
                raise ValidationError(
                    "inspection_limit_exceeded",
                    "PDF provenance metadata is too large to inspect.",
                )
            item = _resolve(pending.pop())
            if id(item) in seen:
                _reject()
            if isinstance(item, (DictionaryObject, ArrayObject)):
                if isinstance(item, StreamObject):
                    _reject()
                seen.add(id(item))
                objects.append(item)
                if visited_count + len(pending) + len(item) > 64:
                    raise ValidationError(
                        "inspection_limit_exceeded",
                        "PDF provenance metadata is too large to inspect.",
                    )
                if isinstance(item, DictionaryObject):
                    if set(item) - _STATIC_METADATA_KEYS:
                        _reject()
                    pending.extend(item.values())
                else:
                    pending.extend(item)
            elif item is not None and not isinstance(
                item,
                (
                    NameObject,
                    TextStringObject,
                    ByteStringObject,
                    NumberObject,
                    FloatObject,
                    BooleanObject,
                    NullObject,
                ),
            ):
                _reject()
    return tuple(objects)
