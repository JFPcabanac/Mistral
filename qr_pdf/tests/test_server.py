import json
import threading
import unittest
import urllib.request
from urllib.error import HTTPError

import cv2
import pymupdf

from qr_pdf.server import create_server, decode_image, render_pdf


def make_qr_png(text):
    encoder = cv2.QRCodeEncoder_create()
    image = encoder.encode(text)
    ok, buffer = cv2.imencode(".png", image)
    if not ok:
        raise RuntimeError("Impossible de créer le QR code de test.")
    return buffer.tobytes()


def make_pdf_with_qr(text):
    png = make_qr_png(text)
    document = pymupdf.open()
    page = document.new_page(width=300, height=300)
    page.insert_image(pymupdf.Rect(40, 40, 260, 260), stream=png)
    data = document.tobytes()
    document.close()
    return data


class QrPdfServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = create_server(port=0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_decode_qr_image(self):
        result = decode_image(make_qr_png("Bonjour QR"))
        self.assertTrue(result["found"])
        self.assertEqual(result["text"], "Bonjour QR")

    def test_pdf_rendering_preserves_qr(self):
        pages = render_pdf(make_pdf_with_qr("PDF QR"))
        self.assertEqual(len(pages), 1)
        result = decode_image(pages[0].png)
        self.assertTrue(result["found"])
        self.assertEqual(result["text"], "PDF QR")

    def test_http_pdf_and_decode_workflow(self):
        request = urllib.request.Request(
            f"{self.base_url}/api/documents?name=test.pdf",
            data=make_pdf_with_qr("Workflow QR"),
            headers={"Content-Type": "application/pdf"},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 201)
            payload = json.load(response)
        with urllib.request.urlopen(self.base_url + payload["pages"][0]["url"]) as response:
            page_png = response.read()
        request = urllib.request.Request(
            f"{self.base_url}/api/decode",
            data=page_png,
            headers={"Content-Type": "image/png"},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            result = json.load(response)
        self.assertTrue(result["found"])
        self.assertEqual(result["text"], "Workflow QR")

    def test_invalid_pdf_returns_400(self):
        request = urllib.request.Request(
            f"{self.base_url}/api/documents?name=invalid.pdf",
            data=b"not a pdf",
            headers={"Content-Type": "application/pdf"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as context:
            urllib.request.urlopen(request)
        self.assertEqual(context.exception.code, 400)
        context.exception.close()

    def test_invalid_image_is_rejected(self):
        with self.assertRaises(ValueError):
            decode_image(b"not an image")

    def test_index_is_served(self):
        with urllib.request.urlopen(self.base_url + "/") as response:
            body = response.read().decode("utf-8")
        self.assertIn("Lecteur de QR codes PDF", body)


if __name__ == "__main__":
    unittest.main()
