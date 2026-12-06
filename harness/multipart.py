"""Build exact multipart wire fixtures for tests and measured requests."""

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


def multipart(name, payload, variant="regular", *, filename="sample.bin", boundary=BOUNDARY):
    filenames = {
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
    file_field = "attachment" if variant == "wrong-file-field" else "file"
    file = part(file_field, payload, filenames.get(variant, filename), file_type)
    id_part = part("documentId", name.encode("ascii"))
    parts = ordered_parts(variant, file, id_part, name, payload, file_type)
    kickoff = b"--" + boundary.encode("ascii")
    return b"".join(kickoff + b"\r\n" + value + b"\r\n" for value in parts) + kickoff + b"--\r\n"
