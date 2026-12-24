"""Small files made for tests. Nothing in them is real."""

import io
import zlib

from pypdf import PdfReader, PdfWriter


def make_pdf(*pages: str, raw: bytes | None = None, extra: str = "", compress=False) -> bytes:
    """A PDF with one line of text per line of each page. `raw` replaces every page's content."""
    objects = ["<< /Type /Catalog /Pages 2 0 R " + extra + " >>", ""]
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    kids = []
    for page in pages:
        lines = [
            line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
            for line in page.split("\n")
        ]
        shown = " T* ".join(f"({line}) Tj" for line in lines if line)
        stream = raw or f"BT /F1 12 Tf 14 TL 40 800 Td {shown} ET".encode("latin-1")
        filters = ""
        if compress:
            stream, filters = zlib.compress(stream), "/Filter /FlateDecode "
        objects.append((f"<< {filters}/Length {len(stream)} >>\nstream\n", stream))
        kids.append(len(objects) + 1)
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {len(objects)} 0 R >>"
        )
    references = " ".join(f"{kid} 0 R" for kid in kids)
    objects[1] = f"<< /Type /Pages /Kids [{references}] /Count {len(kids)} >>"
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode())
        if isinstance(body, tuple):
            out.write(body[0].encode() + body[1] + b"\nendstream")
        else:
            out.write(body.encode("latin-1"))
        out.write(b"\nendobj\n")
    table = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    out.write(b"".join(f"{offset:010} 00000 n \n".encode() for offset in offsets))
    trailer = f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{table}\n%%EOF\n"
    out.write(trailer.encode())
    return out.getvalue()


def encrypt(pdf: bytes, password: str) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf)))
    writer.encrypt(user_password=password, owner_password="owner", algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
