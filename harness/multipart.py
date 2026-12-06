"""Build exact multipart wire fixtures for tests and measured requests."""

FORM_DATA_PREFIX = b"form-data;"
BOUNDARY = "check-boundary"


def part(field, data, filename=None, media=None):
    disposition = f'Content-Disposition: form-data; name="{field}"'
    if filename is not None:
        disposition += f'; filename="{filename}"'
    if media is not None:
        disposition += f"\r\nContent-Type: {media}"
    return disposition.encode("ascii") + b"\r\n\r\n" + data


def ordered_parts(variant, file, id_part, name, payload, media):
    if variant == "binary-first":
        return [file, id_part]
    if variant == "file-first-duplicate-id":
        return [file, id_part, part("documentId", b"other-id")]
    parts = []
    if variant == "id-as-file":
        parts.append(part("documentId", name.encode("ascii"), "id.txt", "text/plain"))
    elif variant != "missing-id":
        parts.append(id_part)
    if variant == "duplicate-id":
        parts.append(id_part)
    if variant == "extra-field":
        parts.append(part("unknown", b"value"))
    if variant != "missing-file":
        parts.append(file)
    if variant == "duplicate-file":
        parts.append(part("file", payload, "extra.bin", media))
    return parts


def duplicate_disposition(value, order):
    header, rest = value.split(b"\r\n", 1)
    other = header.replace(FORM_DATA_PREFIX, b"attachment;", 1)
    headers = {
        "valid-first": (header, other),
        "valid-last": (other, header),
        "repeated-valid": (header, header),
    }
    return b"\r\n".join((*headers[order], rest))


def multipart(name, payload, variant="regular", *, filename="sample.bin", boundary=BOUNDARY):
    filenames = {
        "slash-filename": "/sample.bin",
        "invalid-filename": "bad name.bin",
        "punctuation-filename": "part+two.bin",
        "longest-filename": "A-_." + "0" * 124,
        "overlong-filename": "A-_." + "0" * 125,
        "empty-filename": "",
        "binary-first": "binary.bin",
    }
    file_type = {
        "wrong-type": "text/plain",
        "missing-type": None,
        "duplicate-wrong-type": "text/plain\r\nContent-Type: application/json",
    }.get(variant, "application/octet-stream")
    file_field = {"wrong-file-field": "attachment", "slash-file-field": "/file"}.get(
        variant, "file"
    )
    file = part(file_field, payload, filenames.get(variant, filename), file_type)
    id_field = "/documentId" if variant == "slash-id-field" else "documentId"
    id_media = {
        "ascii-text-field": "text/plain; charset=US-ASCII",
        "ascii-alias": "text/plain; charset=ASCII",
    }.get(variant)
    id_part = part(id_field, name.encode("ascii"), media=id_media)
    if variant == "malformed-field":
        id_part = id_part.replace(b'; name="documentId"', b"; name", 1)
    if variant == "unnamed-id":
        id_part = id_part.replace(b'; name="documentId"', b"", 1)
    if variant == "unnamed-file":
        file = file.replace(b'; name="file"', b"", 1)
    if variant == "inline-id":
        id_part = id_part.replace(FORM_DATA_PREFIX, b"inline;", 1)
    if variant == "attachment-file":
        file = file.replace(FORM_DATA_PREFIX, b"attachment;", 1)
    if variant in ("id-valid-first", "id-valid-last"):
        id_part = duplicate_disposition(id_part, variant.removeprefix("id-"))
    if variant in ("file-valid-first", "file-valid-last", "file-repeated-valid"):
        file = duplicate_disposition(file, variant.removeprefix("file-"))
    parts = ordered_parts(variant, file, id_part, name, payload, file_type)
    kickoff = b"--" + boundary.encode("ascii")
    return b"".join(kickoff + b"\r\n" + value + b"\r\n" for value in parts) + kickoff + b"--\r\n"
