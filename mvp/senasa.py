"""Consulta opcional al portal público SIGIA de SENASA.

El portal no ofrece una API documentada para este flujo. Las peticiones replican
las llamadas HTTP estándar de su interfaz web sin depender de Chrome/Selenium ni
paquetes externos; un error de consulta nunca debe ocultar la detección de YOLO.
"""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode

SIGIA_BASE = "https://servicios.senasa.gob.pe/SIGIAWeb"
SIGIA_URL = f"{SIGIA_BASE}/sigia_consulta_plaga.html"
SIGIA_CONSULTAS_URL = f"{SIGIA_BASE}/consultas"
SIGIA_REPORT_URL = f"{SIGIA_BASE}/report"
SIGIA_REPORT_NAME = ".//consultas/reports/report_plaga_cultivo_prod"

REQUEST_TIMEOUT_S = 25

# Términos probados contra el buscador literal de SIGIA (maneja sinónimos y dobles espacios).
MAPEO_PLAGAS = {
    "spodoptera eridania adulto": ("Spodoptera eridania", False),
    "spodoptera eridania larva": ("Spodoptera eridania", False),
    "Chrysodeixis includens adulto": ("includens", False),
    "Chrysodeixis includens larva": ("includens", False),
    "Chloridea virescens adulto": ("Chloridea", False),
    "Chloridea virescens larva": ("Chloridea", False),
    "prodiplosis longifila larva": ("CARACHA", True),
}

_FORM_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "https://servicios.senasa.gob.pe",
    "Referer": SIGIA_URL,
    "User-Agent": "Mozilla/5.0 (compatible; VigiaEsparrago/1.0)",
}


def _clean_text(value: Any) -> str:
    """Normaliza espacios internos y convierte valores nulos en cadena vacía."""
    if value is None:
        return ""
    return " ".join(str(value).split())


def _strip_accents_lower(text: str) -> str:
    """Devuelve texto en minúsculas sin tildes ni espacios redundantes."""
    normalized = unicodedata.normalize("NFKD", _clean_text(text))
    without_marks = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return without_marks.lower()


def _slug_for_class(class_name: str) -> str:
    """Genera un identificador limpio para el nombre del archivo PDF descargado."""
    tokens = [t for t in _clean_text(class_name).split() if t.lower() not in {"adulto", "larva"}]
    base = "_".join(tokens) if tokens else "plaga"
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_")
    return cleaned or "plaga"


def _validate_sigia_url(url: str) -> None:
    """Restringe las peticiones salientes exclusivamente al origen oficial de SIGIA."""
    if not url.startswith(SIGIA_BASE):
        raise ValueError(f"URL no permitida para SIGIA: {url}")


def _post_form(
    opener: Callable[..., Any],
    url: str,
    params: dict[str, Any],
    timeout: int = REQUEST_TIMEOUT_S,
) -> tuple[bytes, dict[str, str]]:
    """Envía un POST form-urlencoded codificando espacios con %20 como ExtJS."""
    _validate_sigia_url(url)
    encoded = urlencode(params, quote_via=quote).encode("utf-8")
    req = urllib.request.Request(url, data=encoded, headers=dict(_FORM_HEADERS), method="POST")
    try:
        with opener(req, timeout=timeout) as response:
            body = response.read()
            headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
            return body, headers
    except TimeoutError as exc:
        raise RuntimeError("SIGIA de SENASA tardó demasiado en responder.") from exc
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"El portal SIGIA de SENASA respondió con error HTTP {exc.code}.") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise RuntimeError("SIGIA de SENASA tardó demasiado en responder.") from exc
        raise RuntimeError("No se pudo conectar con el portal SIGIA de SENASA.") from exc
    except OSError as exc:
        raise RuntimeError("No se pudo conectar con el portal SIGIA de SENASA.") from exc


def _select_pest_row(rows: list[Any], class_name: str, term: str) -> list[Any]:
    """Elige la fila de plaga correcta dentro de la respuesta de GETLIST."""
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"SIGIA no devolvió resultados para '{class_name}'.")

    expected_tokens = [
        _strip_accents_lower(tok)
        for tok in _clean_text(class_name).split()
        if tok.lower() not in {"adulto", "larva"}
    ]
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        sci_norm = _strip_accents_lower(str(row[1]))
        if expected_tokens and all(tok in sci_norm for tok in expected_tokens):
            return list(row)

    term_norm = _strip_accents_lower(term)
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        if term_norm and (term_norm in _strip_accents_lower(str(row[1])) or term_norm in _strip_accents_lower(str(row[2]))):
            return list(row)

    if len(rows) == 1 and isinstance(rows[0], (list, tuple)) and len(rows[0]) >= 2:
        return list(rows[0])
    raise RuntimeError(f"No se encontró coincidencia exacta en SIGIA para '{class_name}'.")


def _select_esparrago_crop(rows: list[Any]) -> str:
    """Selecciona el ID de Espárrago (Asparagus officinalis) evitando otros Asparagus."""
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("SIGIA no devolvió cultivos registrados para esta plaga.")

    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        crop_id = _clean_text(row[0])
        sci_norm = _strip_accents_lower(str(row[1]))
        common_norm = _strip_accents_lower(str(row[2]))
        if common_norm == "esparrago" or sci_norm.startswith("asparagus officinalis"):
            return crop_id
    raise RuntimeError("La plaga consultada no registra el cultivo Espárrago en SIGIA.")


def _parse_json_products(rows: Any) -> list[dict[str, str]]:
    """Convierte las filas crudas de 23 columnas de SIGIA al esquema esperado por la UI."""
    if not isinstance(rows, list):
        return []
    products: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 22:
            continue
        registration = _clean_text(row[4])
        name = _clean_text(row[1])
        if not registration or not name:
            continue
        key = (registration, name)
        if key in seen:
            continue
        seen.add(key)
        products.append({
            "registration": registration,
            "name": name,
            "owner": _clean_text(row[3]),
            "ingredient": _clean_text(row[5]),
            "category": _clean_text(row[6]),
            "unit": _clean_text(row[14]),
            "dose_ha": _clean_text(row[15]),
            "dose_pct": _clean_text(row[16]),
            "dose": _clean_text(row[18]),
            "lmr": _clean_text(row[19]),
            "pc": _clean_text(row[20]),
            "notes": _clean_text(row[21]),
        })
    return products


def _extract_report_filename(headers: dict[str, str], body_bytes: bytes) -> str:
    """Lee el nombre del PDF generado desde X-JSON (o cuerpo JSON si existiera)."""
    raw_meta = headers.get("x-json") or body_bytes.decode("utf-8", errors="replace")
    raw_meta = raw_meta.strip()
    if not raw_meta:
        raise RuntimeError("SIGIA no devolvió el identificador del PDF generado.")
    try:
        payload = json.loads(raw_meta)
    except json.JSONDecodeError as exc:
        raise RuntimeError("SIGIA devolvió una respuesta inválida al generar el PDF.") from exc

    url_file = _clean_text(payload.get("urlFile")) if isinstance(payload, dict) else ""
    if not url_file or "/" in url_file or "\\" in url_file or ".." in url_file:
        raise RuntimeError("SIGIA no entregó un nombre de archivo PDF válido.")
    return url_file


def consultar_sigia_con_productos(
    class_name: str,
    output_dir: Path,
    opener: Callable[..., Any] | None = None,
) -> tuple[Path, list[dict[str, str]]]:
    """Consulta plaga, cultivo espárrago, productos y descarga el PDF oficial de SIGIA."""
    if class_name not in MAPEO_PLAGAS:
        raise ValueError("La clase no tiene una búsqueda configurada en SIGIA.")

    term, is_common_name = MAPEO_PLAGAS[class_name]
    output_dir.mkdir(parents=True, exist_ok=True)
    http_open = opener or urllib.request.urlopen

    search_params = {
        "C": "PLAGA",
        "S": "GETLIST",
        "nombrecomun": term if is_common_name else "",
        "nombrecientifico": "" if is_common_name else term,
    }
    pest_body, _ = _post_form(http_open, SIGIA_CONSULTAS_URL, search_params)
    try:
        pest_rows = json.loads(pest_body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError("SIGIA devolvió una respuesta no válida al buscar la plaga.") from exc
    pest_row = _select_pest_row(pest_rows, class_name, term)
    plaga_id = _clean_text(pest_row[0])

    crop_body, _ = _post_form(http_open, SIGIA_CONSULTAS_URL, {
        "C": "PLAGA",
        "S": "CULTIVOGETLIST",
        "plagaid": plaga_id,
    })
    try:
        crop_rows = json.loads(crop_body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError("SIGIA devolvió una respuesta no válida al consultar cultivos.") from exc
    cultivo_id = _select_esparrago_crop(crop_rows)

    prod_body, _ = _post_form(http_open, SIGIA_CONSULTAS_URL, {
        "C": "PLAGA",
        "S": "CULTIVOPRODUCTOGETLIST",
        "plagaid": plaga_id,
        "cultivos": cultivo_id,
    })
    try:
        prod_rows = json.loads(prod_body.decode("utf-8", errors="replace"))
    except ValueError:
        prod_rows = []
    products = _parse_json_products(prod_rows)

    report_body, report_headers = _post_form(http_open, SIGIA_REPORT_URL, {
        "reportname": SIGIA_REPORT_NAME,
        "outputtype": "PDF",
        "paramstoreport": json.dumps({"cultivo": cultivo_id, "plaga": plaga_id}, separators=(",", ":")),
    })
    url_file = _extract_report_filename(report_headers, report_body)

    download_url = f"{SIGIA_REPORT_URL}?{urlencode({'c': 'dl', 'f': url_file})}"
    _validate_sigia_url(download_url)
    dl_req = urllib.request.Request(
        download_url,
        headers={"Referer": SIGIA_URL, "User-Agent": _FORM_HEADERS["User-Agent"]},
        method="GET",
    )
    try:
        with http_open(dl_req, timeout=REQUEST_TIMEOUT_S) as pdf_resp:
            pdf_bytes = pdf_resp.read() or b""
    except TimeoutError as exc:
        raise RuntimeError("La descarga del PDF de SIGIA tardó demasiado.") from exc
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"No se pudo descargar el PDF desde SIGIA (HTTP {exc.code}).") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise RuntimeError("La descarga del PDF de SIGIA tardó demasiado.") from exc
        raise RuntimeError("No se pudo descargar el archivo PDF desde SIGIA.") from exc
    except OSError as exc:
        raise RuntimeError("No se pudo descargar el archivo PDF desde SIGIA.") from exc

    if len(pdf_bytes) <= 100 or not pdf_bytes.startswith(b"%PDF-"):
        raise RuntimeError("SIGIA no entregó un documento PDF válido.")

    pdf_path = output_dir / f"SIGIA_Esparrago_{_slug_for_class(class_name)}.pdf"
    pdf_path.write_bytes(pdf_bytes)

    if not products:
        try:
            products = extraer_productos(pdf_path)
        except Exception:
            products = []

    return pdf_path, products


def consultar_sigia(class_name: str, output_dir: Path, opener: Callable[..., Any] | None = None) -> Path:
    """Busca plaga y cultivo en SIGIA; devuelve la ruta del PDF descargado."""
    pdf_path, _ = consultar_sigia_con_productos(class_name, output_dir, opener=opener)
    return pdf_path


def extraer_productos(pdf_path: Path) -> list[dict[str, str]]:
    """Extrae filas tabulares del PDF sin interpretar vigencia ni recomendar dosis."""
    import pdfplumber

    products = []
    seen = set()
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables():
                for row in table:
                    if len(row) != 12:
                        continue
                    cells = [" ".join((value or "").split()) for value in row]
                    registration, name, owner, ingredient, category, unit, dose_ha, dose_pct, dose, lmr, pc, notes = cells
                    if not registration or not name or "registro" in registration.lower():
                        continue
                    key = (registration, name)
                    if key in seen:
                        continue
                    seen.add(key)
                    products.append({
                        "registration": registration, "name": name, "owner": owner,
                        "ingredient": ingredient, "category": category, "unit": unit,
                        "dose_ha": dose_ha, "dose_pct": dose_pct, "dose": dose,
                        "lmr": lmr, "pc": pc, "notes": notes,
                    })
    return products
