"""MVP de inspección de plagas de espárrago con YOLO y consulta SIGIA."""

from __future__ import annotations

import base64
import io
import json
import math
import os
import secrets
import sqlite3
import threading
import time
import uuid
import zipfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader

import general_classifier
import pdf_processor
from accounts import Accounts, PLANS, init_tables
from senasa import MAPEO_PLAGAS, SIGIA_URL, consultar_sigia, consultar_sigia_con_productos, extraer_productos

ROOT = Path(__file__).resolve().parent
MODEL_PATH = ROOT / "models" / "esparragos_yolov8n_v2.pt"
CANDIDATE_PATH = ROOT / "models" / "esparragos_yolo26n_semisupervisado.pt"
COMPARISON_PATH = ROOT / "training_runs" / "yolo26n_semisupervised_v3" / "external_holdout_comparison.json"
DATA_DIR = ROOT / "data"
IMAGE_DIR = DATA_DIR / "hallazgos"
PDF_DIR = DATA_DIR / "senasa"
DB_PATH = DATA_DIR / "hallazgos.sqlite3"
CLASS_NAMES = [
    "Chloridea virescens adulto", "Chloridea virescens larva",
    "Chrysodeixis includens adulto", "Chrysodeixis includens larva",
    "prodiplosis longifila larva", "spodoptera eridania adulto",
    "spodoptera eridania larva",
]
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_SIDE = 1600

_models: dict[str, object] = {}
_model_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def get_model(key: str = "baseline"):
    paths = {"baseline": MODEL_PATH, "candidate": CANDIDATE_PATH}
    if key not in paths:
        raise ValueError("Modelo no reconocido.")
    if key not in _models:
        from ultralytics import YOLO

        if not paths[key].is_file():
            raise FileNotFoundError(f"Falta el modelo: {paths[key]}")
        _models[key] = YOLO(str(paths[key]))
    return _models[key]


@contextmanager
def db_connection():
    DATA_DIR.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def init_db():
    with db_connection() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS hallazgos (
                id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                sector TEXT NOT NULL,
                lat REAL,
                lon REAL,
                observations TEXT NOT NULL,
                detections_json TEXT NOT NULL,
                image_name TEXT NOT NULL
            )
        """)
        columns = {row[1] for row in con.execute("PRAGMA table_info(hallazgos)")}
        if "status" not in columns:
            con.execute("ALTER TABLE hallazgos ADD COLUMN status TEXT NOT NULL DEFAULT 'pendiente'")
        if "reviewed_at" not in columns:
            con.execute("ALTER TABLE hallazgos ADD COLUMN reviewed_at TEXT")
        if "model_name" not in columns:
            con.execute("ALTER TABLE hallazgos ADD COLUMN model_name TEXT NOT NULL DEFAULT 'desconocido'")
        if "owner_id" not in columns:
            con.execute("ALTER TABLE hallazgos ADD COLUMN owner_id TEXT")
        con.execute("CREATE INDEX IF NOT EXISTS ix_hallazgos_owner_date ON hallazgos(owner_id,created_at)")
        init_tables(con)


def read_image(raw: bytes) -> Image.Image:
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("La imagen debe pesar entre 1 byte y 10 MB.")
    try:
        image = Image.open(io.BytesIO(raw))
        image.verify()
        image = Image.open(io.BytesIO(raw))
        image = ImageOps.exif_transpose(image).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("El archivo no es una imagen válida.") from exc
    if image.width < 32 or image.height < 32:
        raise ValueError("La imagen es demasiado pequeña.")
    image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    return image


def predict_image(image: Image.Image, confidence: float, model_key: str = "baseline"):
    start = time.perf_counter()
    with _model_lock:
        result = get_model(model_key).predict(image, conf=confidence, imgsz=640, verbose=False)[0]
    detections = []
    for box in result.boxes:
        class_id = int(box.cls.item())
        detections.append({
            "class_id": class_id,
            "class_name": result.names[class_id],
            "confidence": round(float(box.conf.item()), 4),
            "xyxy": [round(float(v), 1) for v in box.xyxy[0].tolist()],
        })
    return {
        "width": image.width,
        "height": image.height,
        "detections": detections,
        "counts": dict(Counter(d["class_name"] for d in detections)),
        "inference_ms": round((time.perf_counter() - start) * 1000),
        "model": (MODEL_PATH if model_key == "baseline" else CANDIDATE_PATH).name,
    }


def create_app():
    app = Flask(__name__)
    if os.environ.get("AGRI_ENV") == "production" and not os.environ.get("AGRI_SECRET_KEY"):
        raise RuntimeError("AGRI_SECRET_KEY es obligatorio en producción")
    app.config["SECRET_KEY"] = os.environ.get("AGRI_SECRET_KEY") or secrets.token_hex(32)
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get("AGRI_ENV") == "production"
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)
    # JSON data URLs inflate JPEG bytes by about one third.
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
    init_db()
    auth = Accounts(db_connection)
    auth.install(app)

    @app.get("/")
    def portal():
        return render_template("portal.html", classifier_available=general_classifier.available(),
                               classifier_variant=general_classifier.MODEL_VARIANT)

    @app.get("/esparrago")
    def index():
        return render_template("index.html", sigia_url=SIGIA_URL, class_names=CLASS_NAMES,
                               candidate_available=CANDIDATE_PATH.is_file())

    @app.get("/general")
    def general():
        return render_template("general.html", classifier_available=general_classifier.available(),
                               image_size=general_classifier.IMAGE_SIZE,
                               classifier_variant=general_classifier.MODEL_VARIANT)

    @app.get("/cultivo-3d")
    def cultivation_scene():
        return render_template("cultivo_3d.html")

    @app.get("/senasa")
    def senasa_redirect():
        return redirect("/esparrago#senasa")

    @app.get("/api/cultivo/resumen")
    def cultivation_summary():
        user, response = auth.require_api_user()
        if response:
            return response
        with db_connection() as con:
            totals = con.execute("SELECT COUNT(*) total,SUM(CASE WHEN status='confirmado' THEN 1 ELSE 0 END) confirmed FROM hallazgos WHERE owner_id=?", (user["id"],)).fetchone()
            rows = con.execute("SELECT status,detections_json FROM hallazgos WHERE owner_id=? ORDER BY created_at DESC LIMIT 100", (user["id"],)).fetchall()
        classes = Counter(d["class_name"] for row in rows for d in json.loads(row["detections_json"]))
        return jsonify(inspections=totals["total"], confirmed=totals["confirmed"] or 0,
                       recent_class_counts=dict(classes.most_common(5)), source="inspecciones_propias")

    @app.post("/api/cultivo/analizar-pdf")
    def analyze_cultivo_pdf():
        user, response = auth.require_api_user()
        if response:
            return response
        auth.require_csrf()
        file = request.files.get("reporte") or request.files.get("file")
        if file is None or not file.filename:
            return jsonify(error="Selecciona un archivo PDF con el reporte de campo."), 400

        try:
            confidence = float(request.form.get("confidence", "0.30"))
            if not 0.1 <= confidence <= 0.95:
                raise ValueError()
        except (TypeError, ValueError):
            return jsonify(error="La confianza debe ser un número entre 0.10 y 0.95."), 400

        try:
            pdf_bytes = file.read(pdf_processor.MAX_PDF_BYTES + 1)
            images = pdf_processor.extract_images_from_pdf(pdf_bytes)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            app.logger.exception("Error al extraer imágenes del PDF")
            return jsonify(error="No se pudo procesar el archivo PDF."), 400

        with db_connection() as con:
            plan_row = con.execute("SELECT plan FROM users WHERE id=? AND active=1", (user["id"],)).fetchone()
            if plan_row:
                limit = PLANS[plan_row["plan"]]["limit"]
                used = auth.usage(con, user["id"])
                if user["role"] != "superadmin" and used >= limit:
                    return jsonify(error=f"Alcanzaste el límite mensual de tu plan ({limit} inspecciones).", upgrade_url="/planes"), 429

        start = time.perf_counter()
        num_images = len(images)
        cols = 3 if num_images <= 6 else (4 if num_images <= 12 else 5)
        rows = math.ceil(num_images / cols)

        plants = []
        pests_counter = Counter()

        for idx, img in enumerate(images):
            pred = predict_image(img, confidence=confidence, model_key="baseline")
            dets = pred["detections"]
            for d in dets:
                pests_counter[d["class_name"]] += 1

            status = "alerta" if len(dets) > 0 else "limpio"
            data_url = pdf_processor.image_to_base64_data_url(img)

            plants.append({
                "id": idx + 1,
                "row": idx // cols,
                "col": idx % cols,
                "status": status,
                "detections": dets,
                "counts": pred["counts"],
                "width": pred["width"],
                "height": pred["height"],
                "image": data_url,
            })

        healthy_count = sum(1 for p in plants if p["status"] == "limpio")
        infested_count = sum(1 for p in plants if p["status"] == "alerta")

        return jsonify({
            "success": True,
            "filename": Path(file.filename).name,
            "total_plants": num_images,
            "healthy_count": healthy_count,
            "infested_count": infested_count,
            "grid": {"rows": rows, "cols": cols},
            "pests_summary": dict(pests_counter),
            "plants": plants,
            "elapsed_ms": round((time.perf_counter() - start) * 1000),
        })

    @app.post("/api/cultivo/guardar-lote")
    def save_batch():
        user, response = auth.require_api_user()
        if response:
            return response
        auth.require_csrf()
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify(error="El cuerpo debe ser un objeto JSON."), 400
        sector = str(body.get("sector", "Lote 3D - Reporte PDF")).strip()[:100] or "Lote 3D - Reporte PDF"
        plants = body.get("plants", [])
        if not isinstance(plants, list) or not plants:
            return jsonify(error="No se enviaron plantas para guardar."), 400
        if len(plants) > 50:
            return jsonify(error="El lote excede el límite de 50 registros."), 400

        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        saved_count = 0
        now_str = datetime.now(timezone.utc).isoformat()

        try:
            with db_connection() as con:
                con.execute("BEGIN IMMEDIATE")
                plan_row = con.execute("SELECT plan FROM users WHERE id=? AND active=1", (user["id"],)).fetchone()
                if plan_row is None:
                    return jsonify(error="Tu sesión ya no está activa."), 401
                limit = PLANS[plan_row["plan"]]["limit"]

                for plant in plants:
                    if user["role"] != "superadmin" and auth.usage(con, user["id"]) >= limit:
                        break
                    data_url = plant.get("image", "")
                    if not isinstance(data_url, str) or "," not in data_url:
                        continue
                    try:
                        raw = base64.b64decode(data_url.split(",", 1)[1], validate=True)
                        image = read_image(raw)
                    except Exception:
                        continue

                    raw_detections = plant.get("detections", [])
                    cleaned = []
                    for d in raw_detections:
                        if isinstance(d, dict) and d.get("class_name") in CLASS_NAMES:
                            cleaned.append({
                                "class_name": d["class_name"],
                                "confidence": float(d.get("confidence", 0)),
                                "xyxy": [float(c) for c in d.get("xyxy", [0, 0, 10, 10])],
                                "manual": False
                            })

                    finding_id = uuid.uuid4().hex
                    image_name = finding_id + ".jpg"
                    image_path = IMAGE_DIR / image_name
                    image.save(image_path, "JPEG", quality=88)

                    # Las predicciones del PDF requieren revisión humana antes de exportarse.
                    status = "pendiente"
                    obs = f"Inspección 3D / Planta #{plant.get('id', saved_count + 1)}"
                    con.execute(
                        "INSERT INTO hallazgos (id,created_at,sector,lat,lon,observations,detections_json,image_name,status,reviewed_at,model_name,owner_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (finding_id, now_str, sector, None, None, obs, json.dumps(cleaned), image_name, status,
                         None, MODEL_PATH.name, user["id"])
                    )
                    saved_count += 1
        except Exception:
            app.logger.exception("Error al guardar lote de hallazgos")
            return jsonify(error="Ocurrió un error al guardar el lote en el historial."), 500

        return jsonify(saved_count=saved_count, message=f"Se guardaron {saved_count} inspecciones en tu historial."), 201

    @app.post("/api/classify")
    def classify():
        if not general_classifier.available():
            return jsonify(error="El clasificador general no está instalado en este servidor."), 503
        file = request.files.get("image")
        if file is None:
            return jsonify(error="Selecciona una fotografía de una plaga."), 400
        try:
            image = read_image(file.read(MAX_IMAGE_BYTES + 1))
            return jsonify(general_classifier.classify_image(image))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            app.logger.exception("Error durante la clasificación general")
            return jsonify(error="No se pudo clasificar la fotografía."), 500

    @app.get("/api/model-comparison")
    def model_comparison():
        if not COMPARISON_PATH.is_file():
            return jsonify(error="La comparación aún no está disponible."), 404
        report = json.loads(COMPARISON_PATH.read_text(encoding="utf-8"))
        return jsonify({"evaluation": report["evaluation"],
                        "baseline": {key: report["baseline"][key] for key in ("hit_count", "total", "other_class_boxes", "median_inference_ms", "by_class")},
                        "candidate": {key: report["candidate"][key] for key in ("hit_count", "total", "other_class_boxes", "median_inference_ms", "by_class")}})

    @app.post("/api/detect")
    def detect():
        file = request.files.get("image")
        if file is None:
            return jsonify(error="Selecciona una imagen o activa la cámara."), 400
        try:
            confidence = float(request.form.get("confidence", "0.30"))
            if not 0.1 <= confidence <= 0.95:
                raise ValueError("La confianza debe estar entre 0.10 y 0.95.")
            model_key = request.form.get("model", "baseline")
            if model_key not in {"baseline", "candidate"}:
                raise ValueError("Modelo no reconocido.")
            if model_key == "candidate" and not CANDIDATE_PATH.is_file():
                raise ValueError("El modelo experimental aún no está disponible.")
            image = read_image(file.read(MAX_IMAGE_BYTES + 1))
            return jsonify(predict_image(image, confidence, model_key))
        except (TypeError, ValueError) as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            app.logger.exception("Error durante la inferencia")
            return jsonify(error="No se pudo procesar la imagen."), 500

    @app.post("/api/hallazgos")
    def save_finding():
        user, response = auth.require_api_user()
        if response:
            return response
        auth.require_csrf()
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify(error="El hallazgo debe enviarse como objeto JSON."), 400
        sector = str(body.get("sector", "")).strip()[:100]
        status = body.get("status", "pendiente")
        model_name = body.get("model", "desconocido")
        if not sector:
            return jsonify(error="Indica el sector del cultivo."), 400
        if status not in {"confirmado", "pendiente", "falso_positivo"}:
            return jsonify(error="Estado de revisión no válido."), 400
        if model_name not in {"desconocido", MODEL_PATH.name, CANDIDATE_PATH.name}:
            return jsonify(error="Modelo del hallazgo no válido."), 400
        detections = body.get("detections")
        if not isinstance(detections, list) or len(detections) > 100:
            return jsonify(error="Lista de detecciones no válida."), 400
        if status == "confirmado" and (not body.get("reviewed") or not detections):
            return jsonify(error="Para confirmar, revisa la imagen, las clases y las cajas."), 400
        data_url = body.get("image", "")
        if not isinstance(data_url, str) or "," not in data_url:
            return jsonify(error="Falta la captura del hallazgo."), 400
        try:
            raw = base64.b64decode(data_url.split(",", 1)[1], validate=True)
            image = read_image(raw)
            lat = body.get("lat")
            lon = body.get("lon")
            lat = float(lat) if lat is not None else None
            lon = float(lon) if lon is not None else None
            if lat is not None and not -90 <= lat <= 90:
                raise ValueError()
            if lon is not None and not -180 <= lon <= 180:
                raise ValueError()
            cleaned = []
            for detection in detections:
                name = detection["class_name"]
                xyxy = detection["xyxy"]
                conf = float(detection["confidence"])
                if name not in CLASS_NAMES or not isinstance(xyxy, list) or len(xyxy) != 4 or not math.isfinite(conf) or not 0 <= conf <= 1:
                    raise ValueError()
                coords = [float(n) for n in xyxy]
                if not all(math.isfinite(n) for n in coords):
                    raise ValueError()
                cleaned.append({"class_name": name, "confidence": conf, "xyxy": coords,
                                "manual": detection.get("manual") is True})
            if any(not (0 <= d["xyxy"][0] < d["xyxy"][2] <= image.width and
                        0 <= d["xyxy"][1] < d["xyxy"][3] <= image.height)
                   for d in cleaned):
                raise ValueError()
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, UnidentifiedImageError, OSError):
            return jsonify(error="Los datos del hallazgo no son válidos."), 400
        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        finding_id = uuid.uuid4().hex
        image_name = finding_id + ".jpg"
        image_path = IMAGE_DIR / image_name
        created_at = datetime.now(timezone.utc).isoformat()
        try:
            with db_connection() as con:
                con.execute("BEGIN IMMEDIATE")
                plan_row = con.execute("SELECT plan FROM users WHERE id=? AND active=1", (user["id"],)).fetchone()
                if plan_row is None:
                    return jsonify(error="Tu sesión ya no está activa."), 401
                limit = PLANS[plan_row["plan"]]["limit"]
                if user["role"] != "superadmin" and auth.usage(con, user["id"]) >= limit:
                    return jsonify(error=f"Alcanzaste el límite mensual de {limit} hallazgos del plan {PLANS[plan_row['plan']]['name']}.", upgrade_url="/planes"), 429
                image.save(image_path, "JPEG", quality=88)
                con.execute(
                    "INSERT INTO hallazgos (id,created_at,sector,lat,lon,observations,detections_json,image_name,status,reviewed_at,model_name,owner_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (finding_id, created_at, sector, lat, lon,
                     str(body.get("observations", ""))[:500], json.dumps(cleaned), image_name, status,
                     created_at if status == "confirmado" else None, model_name, user["id"]),
                )
        except Exception:
            image_path.unlink(missing_ok=True)
            raise
        return jsonify(id=finding_id, created_at=created_at), 201

    @app.get("/api/hallazgos")
    def list_findings():
        user, response = auth.require_api_user()
        if response:
            return response
        with db_connection() as con:
            rows = con.execute("SELECT * FROM hallazgos WHERE owner_id=? ORDER BY created_at DESC LIMIT 100", (user["id"],)).fetchall()
        return jsonify([{
            "id": row["id"], "created_at": row["created_at"],
            "sector": row["sector"], "lat": row["lat"], "lon": row["lon"],
            "status": row["status"], "reviewed_at": row["reviewed_at"], "model": row["model_name"],
            "observations": row["observations"],
            "detections": json.loads(row["detections_json"]),
            "image_url": f"/api/hallazgos/{row['id']}/imagen",
        } for row in rows])

    @app.get("/api/hallazgos/<finding_id>/imagen")
    def finding_image(finding_id):
        user, response = auth.require_api_user()
        if response:
            return response
        with db_connection() as con:
            row = con.execute("SELECT image_name FROM hallazgos WHERE id=? AND owner_id=?", (finding_id, user["id"])).fetchone()
        if row is None:
            abort(404)
        return send_file(IMAGE_DIR / row["image_name"], mimetype="image/jpeg")

    @app.get("/api/dataset/export")
    def export_confirmed():
        """Exporta ejemplos revisados; aún requieren curación y split independiente."""
        user, response = auth.require_api_user()
        if response:
            return response
        if user["role"] != "superadmin" and user["plan"] == "gratis":
            return jsonify(error="La exportación está disponible en Campo Pro y Cooperativa.", upgrade_url="/planes"), 403
        with db_connection() as con:
            rows = con.execute("SELECT * FROM hallazgos WHERE owner_id=? AND status='confirmado' AND reviewed_at IS NOT NULL ORDER BY created_at", (user["id"],)).fetchall()
        if not rows:
            return jsonify(error="No hay hallazgos confirmados para exportar."), 404
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("classes.txt", "\n".join(CLASS_NAMES) + "\n")
            z.writestr("README.txt", "Ejemplos confirmados por el supervisor. Revisar etiquetas y separar train/val/test por imagen original o sesión antes de entrenar.\n")
            manifest = []
            for row in rows:
                image_path = IMAGE_DIR / row["image_name"]
                with Image.open(image_path) as image:
                    width, height = image.size
                labels = []
                for detection in json.loads(row["detections_json"]):
                    x1, y1, x2, y2 = detection["xyxy"]
                    labels.append(f"{CLASS_NAMES.index(detection['class_name'])} {(x1+x2)/(2*width):.6f} {(y1+y2)/(2*height):.6f} {(x2-x1)/width:.6f} {(y2-y1)/height:.6f}")
                z.write(image_path, f"images/{row['id']}.jpg")
                z.writestr(f"labels/{row['id']}.txt", "\n".join(labels) + "\n")
                manifest.append({"id": row["id"], "created_at": row["created_at"],
                                 "reviewed_at": row["reviewed_at"], "sector": row["sector"],
                                 "model": row["model_name"], "detection_count": len(labels)})
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        archive.seek(0)
        return send_file(archive, mimetype="application/zip", as_attachment=True,
                         download_name="hallazgos_confirmados_yolo.zip")

    @app.post("/api/senasa/consultas")
    def start_senasa_lookup():
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify(error="La consulta debe enviarse como objeto JSON."), 400
        name = body.get("class_name")
        if name not in MAPEO_PLAGAS:
            return jsonify(error="Clase no reconocida para SIGIA."), 400
        job_id = uuid.uuid4().hex
        with _jobs_lock:
            _jobs[job_id] = {"status": "running", "class_name": name}

        def worker():
            try:
                PDF_DIR.mkdir(parents=True, exist_ok=True)
                result, products = consultar_sigia_con_productos(name, PDF_DIR / job_id)
                pages = len(PdfReader(str(result)).pages)
                with _jobs_lock:
                    _jobs[job_id] = {"status": "success", "class_name": name,
                                     "pdf": str(result), "filename": result.name,
                                     "source": SIGIA_URL,
                                     "pages": pages, "crop": "Espárrago",
                                     "retrieved_at": datetime.now(timezone.utc).isoformat(),
                                     "product_count": len(products), "products": products}
            except (ValueError, RuntimeError) as exc:
                app.logger.exception("Falló consulta a SIGIA")
                with _jobs_lock:
                    _jobs[job_id] = {"status": "error", "class_name": name,
                                     "message": str(exc)[:300], "source": SIGIA_URL}
            except Exception:
                app.logger.exception("Falló consulta a SIGIA")
                with _jobs_lock:
                    _jobs[job_id] = {
                        "status": "error",
                        "class_name": name,
                        "message": "No se pudo consultar SIGIA de SENASA en este momento. Inténtalo de nuevo o abre el portal directamente.",
                        "source": SIGIA_URL,
                    }

        threading.Thread(target=worker, daemon=True).start()
        return jsonify(job_id=job_id, status="running", source=SIGIA_URL), 202

    @app.get("/api/senasa/consultas/<job_id>")
    def senasa_status(job_id):
        with _jobs_lock:
            job = _jobs.get(job_id)
        if job is None:
            abort(404)
        result = {key: value for key, value in job.items() if key not in {"pdf", "products"}}
        if job["status"] == "success":
            result["pdf_url"] = f"/api/senasa/consultas/{job_id}/pdf"
            result["download_url"] = f"/api/senasa/consultas/{job_id}/pdf?download=1"
            result["filename"] = job.get("filename") or Path(job["pdf"]).name
        return jsonify(result)

    @app.get("/api/senasa/consultas/<job_id>/pdf")
    def senasa_pdf(job_id):
        with _jobs_lock:
            job = _jobs.get(job_id)
        if job is None or job["status"] != "success":
            abort(404)
        download = request.args.get("download") == "1"
        filename = job.get("filename") or Path(job["pdf"]).name
        return send_file(job["pdf"], mimetype="application/pdf", as_attachment=download, download_name=filename)

    @app.get("/api/senasa/consultas/<job_id>/productos")
    def senasa_products(job_id):
        with _jobs_lock:
            job = _jobs.get(job_id)
        if job is None or job["status"] != "success":
            abort(404)
        return jsonify(job["products"])

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
