from __future__ import annotations

import argparse
import json
import re
import threading
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np
import pymupdf
import zxingcpp

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_IMAGE_BYTES = 12 * 1024 * 1024
RENDER_SCALE = 2
PAGE_PATH = re.compile(r"^/api/documents/([a-f0-9]{32})/pages/(\d+)\.png$")
STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


@dataclass(frozen=True)
class RenderedPage:
    png: bytes
    width: int
    height: int


@dataclass(frozen=True)
class PdfDocument:
    id: str
    name: str
    pages: tuple[RenderedPage, ...]


class RequestTooLarge(Exception):
    pass


class DocumentStore:
    def __init__(self, max_documents: int = 4) -> None:
        self.max_documents = max_documents
        self._documents: dict[str, PdfDocument] = {}
        self._order: list[str] = []
        self._lock = threading.Lock()

    def add(self, name: str, data: bytes) -> PdfDocument:
        pages = tuple(render_pdf(data))
        document = PdfDocument(uuid.uuid4().hex, name[:255], pages)
        with self._lock:
            self._documents[document.id] = document
            self._order.append(document.id)
            while len(self._order) > self.max_documents:
                oldest = self._order.pop(0)
                self._documents.pop(oldest, None)
        return document

    def get(self, document_id: str) -> PdfDocument | None:
        with self._lock:
            return self._documents.get(document_id)


def render_pdf(data: bytes) -> list[RenderedPage]:
    if not data.startswith(b"%PDF-"):
        raise ValueError("Le fichier sélectionné n’est pas un PDF valide.")
    try:
        document = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ValueError("Le PDF est illisible ou protégé.") from exc
    with document:
        if document.needs_pass:
            raise ValueError("Les PDF protégés par mot de passe ne sont pas pris en charge.")
        if document.page_count == 0:
            raise ValueError("Le PDF ne contient aucune page.")
        pages = []
        for page in document:
            pixmap = page.get_pixmap(
                matrix=pymupdf.Matrix(RENDER_SCALE, RENDER_SCALE),
                alpha=False,
            )
            pages.append(RenderedPage(pixmap.tobytes("png"), pixmap.width, pixmap.height))
    return pages


def decode_image(data: bytes) -> dict[str, object]:
    if not data:
        raise ValueError("L’image est vide.")
    array = np.frombuffer(data, dtype=np.uint8)
    image = cv2.imdecode(array, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("Le format de l’image n’est pas lisible.")
    height, width = image.shape[:2]
    largest_side = max(height, width)
    if largest_side < 300:
        scale = min(12, 300 / largest_side)
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
    barcodes = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode)
    decoded = [barcode.text for barcode in barcodes if barcode.text]
    return {
        "found": bool(decoded),
        "text": decoded[0] if decoded else "",
        "results": [{"text": value} for value in decoded],
    }


def document_payload(document: PdfDocument) -> dict[str, object]:
    return {
        "id": document.id,
        "name": document.name,
        "pages": [
            {
                "number": index,
                "width": page.width,
                "height": page.height,
                "url": f"/api/documents/{document.id}/pages/{index}.png",
            }
            for index, page in enumerate(document.pages, start=1)
        ],
    }


class QrPdfRequestHandler(BaseHTTPRequestHandler):
    server_version = "QrPdf/1.0"

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in STATIC_ROUTES:
            filename, content_type = STATIC_ROUTES[path]
            self._send_bytes(200, (STATIC_DIR / filename).read_bytes(), content_type)
            return
        if path == "/api/health":
            self._send_json(200, {"status": "ok"})
            return
        match = PAGE_PATH.fullmatch(path)
        if match:
            document = self.server.document_store.get(match.group(1))
            page_number = int(match.group(2))
            if document is None or not 1 <= page_number <= len(document.pages):
                self._send_json(404, {"error": "Page introuvable."})
                return
            page = document.pages[page_number - 1]
            self._send_bytes(200, page.png, "image/png")
            return
        self._send_json(404, {"error": "Route introuvable."})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/documents":
                body = self._read_body(MAX_PDF_BYTES)
                name = parse_qs(parsed.query).get("name", ["document.pdf"])[0]
                document = self.server.document_store.add(name, body)
                self._send_json(201, document_payload(document))
                return
            if parsed.path == "/api/decode":
                body = self._read_body(MAX_IMAGE_BYTES)
                self._send_json(200, decode_image(body))
                return
            self._send_json(404, {"error": "Route introuvable."})
        except RequestTooLarge as exc:
            self._send_json(413, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception:
            self._send_json(500, {"error": "Erreur interne du serveur."})

    def _read_body(self, limit: int) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Longueur de requête invalide.") from exc
        if length <= 0:
            raise ValueError("Le corps de la requête est vide.")
        if length > limit:
            self.close_connection = True
            raise RequestTooLarge("Le fichier dépasse la taille maximale autorisée.")
        return self.rfile.read(length)

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; connect-src 'self'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")


class QrPdfHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], store: DocumentStore) -> None:
        self.document_store = store
        super().__init__(address, QrPdfRequestHandler)


def create_server(port: int = 8765, store: DocumentStore | None = None) -> QrPdfHTTPServer:
    return QrPdfHTTPServer(("127.0.0.1", port), store or DocumentStore())


def main() -> None:
    parser = argparse.ArgumentParser(description="Lecture locale de QR codes dans un PDF.")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = create_server(args.port)
    print(f"QR PDF : http://127.0.0.1:{server.server_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
