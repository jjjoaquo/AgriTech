"""Pruebas unitarias e integración para el cliente HTTP de SIGIA–SENASA."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import senasa

try:
    import pypdf
    import app as project
except ImportError:
    pypdf = None
    project = None


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data=None,
        headers: dict[str, str] | None = None,
        content: bytes = b"",
        text: str = "",
    ):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.content = content
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


class _FakeSigiaSession:
    """Simula los endpoints reales de SIGIAWeb (consultas y report)."""

    def __init__(self, *, timeout_on_post: bool = False, empty_pest_list: bool = False):
        self.timeout_on_post = timeout_on_post
        self.empty_pest_list = empty_pest_list
        self.post_calls: list[tuple[str, str]] = []
        self.get_calls: list[tuple[str, dict | None]] = []

    def post(self, url, data=None, headers=None, timeout=None):
        self.post_calls.append((url, str(data or "")))
        if self.timeout_on_post:
            raise requests.Timeout("timed out")

        body = str(data or "")
        if url == senasa.SIGIA_CONSULTAS_URL:
            if "S=GETLIST" in body:
                if self.empty_pest_list:
                    return _FakeResponse(json_data=[])
                if "nombrecientifico=includens" in body:
                    return _FakeResponse(json_data=[
                        ["000063", "Chrysodeixis (=Pseudoplusia)  includens ", "Gusano medidor de la hoja"]
                    ])
                if "nombrecientifico=Chloridea" in body:
                    return _FakeResponse(json_data=[
                        ["028263", "Chloridea  virescens  ", "Gusano perforador grande de la bellota"]
                    ])
                if "nombrecientifico=Spodoptera%20eridania" in body:
                    return _FakeResponse(json_data=[
                        ["000071", "Spodoptera eridania  ", "Caballada (gusano ejército)"]
                    ])
                if "nombrecomun=CARACHA" in body:
                    return _FakeResponse(json_data=[
                        ["000343", "Prodiplosis  longifila ", "Caracha (mosquilla de los brotes)"]
                    ])
                return _FakeResponse(json_data=[])

            if "S=CULTIVOGETLIST" in body:
                return _FakeResponse(json_data=[
                    ["010001", "Asparagus asparagoides  ", "Asparagus", ""],
                    ["020626", "Asparagus officinalis  ", "Espárrago", ""],
                ])

            if "S=CULTIVOPRODUCTOGETLIST" in body:
                return _FakeResponse(json_data=[
                    [
                        "001201000002",
                        "CONDOR WP",
                        "00020002",
                        "HORTUS S A",
                        "PBUA N° 185-SENASA",
                        "BACILLUS THURINGIENSIS VAR KURSTAKI",
                        "Insecticida Biológico",
                        "Ligeramente Peligroso",
                        "020626",
                        "000063",
                        "Asparagus officinalis  ",
                        "Chrysodeixis (=Pseudoplusia)  includens ",
                        "Espárrago",
                        "Gusano medidor de la hoja",
                        "Kilogramo",
                        ".7 - 1.5",
                        ".18 - .4",
                        200,
                        ".35 - .75",
                        "0",
                        "0",
                        "Sin observaciones",
                        "BIOLOGICO",
                    ],
                    # Duplicado con espacios extra que debe deduplicarse
                    [
                        "001201000002",
                        "CONDOR  WP ",
                        "00020002",
                        "HORTUS S A",
                        "PBUA N° 185-SENASA",
                        "BACILLUS THURINGIENSIS VAR KURSTAKI",
                        "Insecticida Biológico",
                        "Ligeramente Peligroso",
                        "020626",
                        "000063",
                        "Asparagus officinalis  ",
                        "Chrysodeixis (=Pseudoplusia)  includens ",
                        "Espárrago",
                        "Gusano medidor de la hoja",
                        "Kilogramo",
                        ".7 - 1.5",
                        ".18 - .4",
                        200,
                        ".35 - .75",
                        "0",
                        "0",
                        "",
                        "BIOLOGICO",
                    ],
                ])

        if url == senasa.SIGIA_REPORT_URL:
            return _FakeResponse(
                headers={"X-JSON": json.dumps({"urlFile": "report_plaga_cultivo_prod-null-1795927055190.pdf"})},
                content=b"",
                text="",
            )

        return _FakeResponse(status_code=404)

    def get(self, url, params=None, headers=None, timeout=None):
        self.get_calls.append((url, params))
        fake_pdf = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + (b"0" * 120) + b"\n%%EOF\n"
        return _FakeResponse(content=fake_pdf)

    def close(self) -> None:
        pass


class TestSenasaHttpClient(unittest.TestCase):
    def test_all_four_pests_resolve_esparrago_and_download_pdf(self):
        cases = [
            ("Chrysodeixis includens larva", "includens", "000063", "SIGIA_Esparrago_Chrysodeixis_includens.pdf"),
            ("Chloridea virescens larva", "Chloridea", "028263", "SIGIA_Esparrago_Chloridea_virescens.pdf"),
            ("spodoptera eridania larva", "Spodoptera%20eridania", "000071", "SIGIA_Esparrago_spodoptera_eridania.pdf"),
            ("prodiplosis longifila larva", "CARACHA", "000343", "SIGIA_Esparrago_prodiplosis_longifila.pdf"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for class_name, expected_encoded, expected_plaga_id, expected_filename in cases:
                with self.subTest(class_name=class_name):
                    session = _FakeSigiaSession()
                    pdf_path, products = senasa.consultar_sigia_con_productos(
                        class_name, Path(tmp), session=session
                    )
                    self.assertTrue(pdf_path.is_file())
                    self.assertEqual(pdf_path.name, expected_filename)
                    self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF-"))
                    self.assertEqual(len(products), 1)
                    self.assertEqual(products[0]["registration"], "PBUA N° 185-SENASA")
                    self.assertEqual(products[0]["name"], "CONDOR WP")

                    # Verifica codificación con %20 y selección exacta de Espárrago (020626)
                    self.assertIn(expected_encoded, session.post_calls[0][1])
                    self.assertIn("cultivos=020626", session.post_calls[2][1])
                    self.assertIn(expected_plaga_id, session.post_calls[3][1])
                    self.assertEqual(
                        session.get_calls[0][1],
                        {"c": "dl", "f": "report_plaga_cultivo_prod-null-1795927055190.pdf"},
                    )

    def test_unmapped_class_raises_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                senasa.consultar_sigia_con_productos("plaga_desconocida", Path(tmp), session=_FakeSigiaSession())

    def test_timeout_and_empty_results_raise_clean_runtime_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError) as ctx_timeout:
                senasa.consultar_sigia_con_productos(
                    "Chloridea virescens larva",
                    Path(tmp),
                    session=_FakeSigiaSession(timeout_on_post=True),
                )
            self.assertIn("tardó demasiado", str(ctx_timeout.exception))

            with self.assertRaises(RuntimeError) as ctx_empty:
                senasa.consultar_sigia_con_productos(
                    "Chrysodeixis includens larva",
                    Path(tmp),
                    session=_FakeSigiaSession(empty_pest_list=True),
                )
            self.assertIn("no devolvió resultados", str(ctx_empty.exception))


class TestSenasaFlaskEndpoints(unittest.TestCase):
    def setUp(self):
        if project is None:
            self.skipTest("Flask no está instalado en este entorno local.")
        self.temp_dir = tempfile.TemporaryDirectory()
        base = Path(self.temp_dir.name)
        self.prev_paths = (project.DATA_DIR, project.IMAGE_DIR, project.PDF_DIR, project.DB_PATH)
        project.DATA_DIR = base
        project.IMAGE_DIR = base / "hallazgos"
        project.PDF_DIR = base / "senasa"
        project.DB_PATH = base / "hallazgos.sqlite3"
        self.app = project.create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        if project is None:
            return
        project.DATA_DIR, project.IMAGE_DIR, project.PDF_DIR, project.DB_PATH = self.prev_paths
        self.temp_dir.cleanup()

    def test_senasa_redirect_and_cultivo3d_button(self):
        resp = self.client.get("/senasa")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].endswith("/esparrago#senasa"))

        c3d = self.client.get("/cultivo-3d")
        self.assertEqual(c3d.status_code, 200)
        html = c3d.get_data(as_text=True)
        self.assertIn('id="modalSigiaBtn"', html)
        self.assertNotIn('href="/senasa"', html)

    def test_senasa_consulta_job_and_pdf_download(self):
        def fake_lookup(class_name: str, output_dir: Path):
            output_dir.mkdir(parents=True, exist_ok=True)
            pdf_path = output_dir / "SIGIA_Esparrago_Chloridea_virescens.pdf"
            writer = pypdf.PdfWriter()
            writer.add_blank_page(width=200, height=200)
            with pdf_path.open("wb") as fh:
                writer.write(fh)
            return pdf_path, [
                {
                    "registration": "PQUA N° 4564-SENASA",
                    "name": "ALFA KING 10 EC",
                    "owner": "LAB FITO",
                    "ingredient": "ALPHA-CYPERMETHRIN",
                    "category": "Insecticida",
                    "unit": "L",
                    "dose_ha": ".5",
                    "dose_pct": "",
                    "dose": "",
                    "lmr": "0.1",
                    "pc": "3",
                    "notes": "",
                }
            ]

        with patch.object(project, "consultar_sigia_con_productos", side_effect=fake_lookup):
            start = self.client.post("/api/senasa/consultas", json={"class_name": "Chloridea virescens larva"})
            self.assertEqual(start.status_code, 202)
            job_id = start.get_json()["job_id"]

            status_payload = None
            for _ in range(30):
                poll = self.client.get(f"/api/senasa/consultas/{job_id}")
                self.assertEqual(poll.status_code, 200)
                status_payload = poll.get_json()
                if status_payload["status"] != "running":
                    break
                time.sleep(0.05)

            self.assertIsNotNone(status_payload)
            self.assertEqual(status_payload["status"], "success")
            self.assertEqual(status_payload["filename"], "SIGIA_Esparrago_Chloridea_virescens.pdf")
            self.assertEqual(status_payload["download_url"], f"/api/senasa/consultas/{job_id}/pdf?download=1")
            self.assertEqual(status_payload["product_count"], 1)

            dl = self.client.get(status_payload["download_url"])
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.mimetype, "application/pdf")
            self.assertIn("attachment", dl.headers.get("Content-Disposition", ""))
            self.assertTrue(dl.data.startswith(b"%PDF-"))
            dl.close()

            prods = self.client.get(f"/api/senasa/consultas/{job_id}/productos")
            self.assertEqual(prods.status_code, 200)
            self.assertEqual(prods.get_json()[0]["name"], "ALFA KING 10 EC")


if __name__ == "__main__":
    unittest.main()
