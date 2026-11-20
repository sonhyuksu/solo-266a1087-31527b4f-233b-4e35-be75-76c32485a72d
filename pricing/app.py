"""Flask application: old-newspaper price-list entry + OCR review.

Upload one page of OCR CSV and the matching page image PNG.  Draw/confirm the
ruling lines that split the page into 品名 / 规格 / 批发价 columns, resolve
every box that does not sit wholly inside a single cell, transcribe the paper
original of each selected cell, then download the three-column CSV and a
review ZIP whose PNGs are matched by a CSV of their own.

The CSV export is the pricing workflow and is unchanged.  The review ZIP is
independent of it: it may be taken while boxes are still pending, in which
case any cell overlapping a pending box is left out.
"""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from pathlib import Path
from urllib.parse import quote

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db
from . import imaging
from . import layout
from .csvparse import CsvError, parse_csv

MAX_CSV_BYTES = 10 * 1024 * 1024
MAX_IMAGE_BYTES = 40 * 1024 * 1024
MAX_UPLOAD_BYTES = max(MAX_CSV_BYTES, MAX_IMAGE_BYTES)

PACK_CSV_NAME = "核对.csv"
PACK_COLUMNS = ["文件名", "原图裁切范围", "人工原文", "OCR文字", "行", "列", "列名"]


class _PackError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.message = message
        self.status = status


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-change-me"),
        DATABASE=os.environ.get("DATABASE", "pricing.sqlite3"),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
    )
    if config:
        app.config.update(config)

    database = app.config["DATABASE"]
    if database != ":memory:":
        Path(database).expanduser().parent.mkdir(parents=True, exist_ok=True)
    db.init_db(database)

    # ------------------------------------------------------------------
    # Per-request connection
    # ------------------------------------------------------------------
    def get_db():
        if "db" not in g:
            g.db = db.connect(app.config["DATABASE"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exception=None):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    def load_job_or_404(job_id):
        job = db.get_job(get_db(), job_id)
        if job is None:
            abort(404)
        return job

    # ------------------------------------------------------------------
    # State computation shared by pages and API
    # ------------------------------------------------------------------
    def job_state(job_id):
        connection = get_db()
        job = load_job_or_404(job_id)
        boxes = db.get_boxes(connection, job_id)
        horizontal, vertical = db.get_lines(connection, job_id)
        image = db.get_image_summary(connection, job_id)
        image_blob_sha = image["pixel_sha"] if image else ""
        annotations = db.get_annotations(connection, job_id)
        invalid = None
        grid = None
        if len(vertical) == 4 and len(horizontal) >= 2:
            grid = layout.Grid(horizontal, vertical)
        else:
            invalid = _invalid_message(len(horizontal), len(vertical))

        decisions = db.get_decisions(connection, job_id)
        if grid is None:
            evaluated = [
                {
                    "box_id": box["id"], "box_ref": box["box_ref"],
                    "text": box["text"], "x1": box["x1"], "y1": box["y1"],
                    "x2": box["x2"], "y2": box["y2"],
                    "status": "pending", "status_label": "待划格线",
                    "row": None, "col": None, "column": None,
                    "cell_key": "", "candidates": [], "decision": None,
                    "manual": False, "note": "格线无效，暂不归位",
                }
                for box in boxes
            ]
            pending = sum(1 for item in evaluated if (item["text"] or "").strip())
            rows = []
            if not invalid:
                invalid = "尚未确认格线"
            cells = []
        else:
            evaluated = layout.evaluate(grid, boxes, decisions)
            pending = layout.pending_count(evaluated)
            rows = layout.build_rows(evaluated)
            cells = _cell_state(connection, job_id, grid, image, image_blob_sha,
                                annotations, evaluated)

        packable = {(cell["row"], cell["col"])
                    for cell in layout.select_pack_cells(cells, evaluated)}
        for cell in cells:
            cell["packable"] = (cell["row"], cell["col"]) in packable

        status_counts = {}
        for item in evaluated:
            status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1

        return {
            "job": job,
            "boxes": evaluated,
            "horizontal": horizontal,
            "vertical": vertical,
            "grid_valid": grid is not None,
            "invalid": invalid,
            "pending": pending,
            "rows": rows,
            "status_counts": status_counts,
            "can_export": grid is not None and pending == 0 and bool(boxes),
            "cells": cells,
            "image": image,
            "annotated_count": sum(1 for cell in cells
                                   if cell["annotation_state"] == "valid"),
            "stale_annotation_count": sum(1 for cell in cells
                                          if cell["annotation_state"] == "stale"),
            "packable_count": sum(1 for cell in cells if cell["packable"]),
            "can_pack": bool(image) and grid is not None,
        }

    def _cell_state(connection, job_id, grid, image, image_sha,
                    annotations, evaluated):
        """Cells of the saved grid, with crop range and annotation status.

        An annotation is identified by its crop, so the lookup here is by
        rounded pixel rectangle: the same pixels cut the same way keep their
        text even when the cell moved to another row/column.  ``positional``
        is the fallback used to show old text on a cell whose crop changed
        (marked stale so it is re-entered).
        """
        width = int(image["width"]) if image else 0
        height = int(image["height"]) if image else 0
        image_obj = None
        by_key = {record["crop_key"]: record for record in annotations}
        positional = {}
        for record in annotations:
            positional[(record["row_no"], record["col_no"])] = record
        cells = []
        for row in range(grid.rows):
            for col in range(grid.cols):
                left, top, right, bottom = grid.cell_rect(row, col)
                crop = layout.pixel_rect((left, top, right, bottom))
                problem = layout.crop_problem(crop, width, height)
                key = layout.pixel_key(crop)
                record = by_key.get(key)
                state = "none"
                if record is not None:
                    if problem is not None:
                        # A crop we cannot cut cannot be verified: keep the
                        # stored text for display but demand a re-entry.
                        state = "stale"
                    else:
                        if image_obj is None:
                            image_obj = _load_cached_image(connection, job_id,
                                                           image_sha)
                        current = imaging.cached_crop_sha(image_sha, image_obj,
                                                          crop)
                        state = layout.annotation_state(record, crop, current)
                elif problem is None:
                    # The crop changed but the cell was annotated before: its
                    # old text is shown and the cell is reported as needing a
                    # re-entry rather than silently losing the work.
                    previous = positional.get((row, col))
                    if previous is not None:
                        record = previous
                        state = "stale"
                if state == "valid":
                    stored_text = record["text"]
                else:
                    stored_text = (record or {}).get("text", "")
                cells.append({
                    "row": row,
                    "col": col,
                    "column": layout.COLUMNS[col],
                    "column_label": layout.COLUMN_LABELS[layout.COLUMNS[col]],
                    "cell_key": grid.cell_key(row, col),
                    "rect": [left, top, right, bottom],
                    "crop_rect": list(crop),
                    "crop_key": key,
                    "annotatable": problem is None,
                    "issue": problem,
                    "annotation_state": state,
                    "text": record["text"] if state == "valid" else "",
                    "stored_text": stored_text,
                    "overlapping_box_ids": [
                        item["box_id"] for item in evaluated
                        if layout.overlap_size(
                            (item["x1"], item["y1"], item["x2"], item["y2"]),
                            (left, top, right, bottom)) > layout.EPS
                    ],
                })
        return cells

    def _load_cached_image(connection, job_id, image_sha):
        blob = db.get_image(connection, job_id)["data"]
        return imaging.cached_image(image_sha, lambda: blob)

    def _invalid_message(h_count, v_count):
        parts = []
        if v_count != 4:
            parts.append(f"竖线为 {v_count} 条，需要恰好 4 条")
        if h_count < 2:
            parts.append(f"横线为 {h_count} 条，至少需要 2 条")
        return "格线无效：" + "；".join(parts) if parts else "格线无效"

    def _crop_context(connection, job_id, row, col):
        """Grid, image row, cell rect and rounded crop for one cell.

        The crop is always derived from the *saved* lines, never from a draft
        on the canvas, so a preview and the annotation it produces describe
        one and the same state.
        """
        horizontal, vertical = db.get_lines(connection, job_id)
        if len(vertical) != 4 or len(horizontal) < 2:
            raise layout.LayoutError(
                _invalid_message(len(horizontal), len(vertical)))
        grid = layout.Grid(horizontal, vertical)
        if not (0 <= row < grid.rows and 0 <= col < grid.cols):
            raise layout.LayoutError("格子不存在，请刷新后重试")
        image = db.get_image(connection, job_id)
        if image is None:
            raise layout.LayoutError("尚未上传原图，无法裁图")
        rect = grid.cell_rect(row, col)
        crop = layout.pixel_rect(rect)
        problem = layout.crop_problem(crop, image["width"], image["height"])
        return grid, image, rect, crop, problem

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------
    @app.get("/")
    def index():
        jobs = db.list_jobs(get_db())
        return render_template("index.html", jobs=jobs)

    @app.get("/healthz")
    def healthz():
        get_db().execute("SELECT 1")
        return jsonify({"ok": True})

    @app.post("/upload")
    def upload():
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            flash("请选择一个 CSV 文件", "error")
            return redirect(url_for("index"))
        filename = os.path.basename(uploaded.filename)
        raw = uploaded.read(MAX_CSV_BYTES + 1)
        if len(raw) > MAX_CSV_BYTES:
            flash("CSV 文件过大（上限 10MB）", "error")
            return redirect(url_for("index"))
        try:
            parsed = parse_csv(raw)
        except CsvError as error:
            for line in [error.message] + error.details:
                flash(line, "error")
            return redirect(url_for("index"))

        connection = get_db()
        job_id = db.create_job(connection, filename)
        db.add_boxes(connection, job_id, parsed.boxes)
        horizontal, vertical = _suggest_lines(parsed.boxes)
        db.set_lines(connection, job_id, horizontal, vertical)
        for warning in parsed.warnings[:20]:
            flash(warning, "warning")
        flash(f"已导入 {len(parsed.boxes)} 个文字框，请核对格线", "success")
        return redirect(url_for("job_view", job_id=job_id))

    @app.get("/jobs/<int:job_id>")
    def job_view(job_id):
        job = load_job_or_404(job_id)
        state = job_state(job_id)
        return render_template(
            "job.html", job=job, state=state, state_json=_json_state(state)
        )

    @app.post("/jobs/<int:job_id>/delete")
    def job_delete(job_id):
        load_job_or_404(job_id)
        db.delete_job(get_db(), job_id)
        flash("已删除该任务", "success")
        return redirect(url_for("index"))

    # ------------------------------------------------------------------
    # Page image
    # ------------------------------------------------------------------
    @app.post("/jobs/<int:job_id>/image")
    def upload_image(job_id):
        load_job_or_404(job_id)
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            flash("请选择一个 PNG 图片", "error")
            return redirect(url_for("job_view", job_id=job_id))
        filename = os.path.basename(uploaded.filename)
        raw = uploaded.read(MAX_IMAGE_BYTES + 1)
        try:
            if len(raw) > MAX_IMAGE_BYTES:
                raise imaging.ImageError("图片过大（上限 40MB）")
            data, width, height, mode, pixel_sha = imaging.canonicalise(raw)
        except imaging.ImageError as error:
            # Nothing was written: the previous image and annotations stay.
            for line in [error.message] + error.details:
                flash(line, "error")
            flash("换图失败，已保留原图和全部标注", "warning")
            return redirect(url_for("job_view", job_id=job_id))
        db.set_image(get_db(), job_id, filename, width, height, mode,
                     pixel_sha, data)
        flash(f"已上传原图 {filename}（{width}×{height}），请核对格线并查看裁片",
              "success")
        return redirect(url_for("job_view", job_id=job_id))

    @app.get("/jobs/<int:job_id>/image.png")
    def job_image(job_id):
        row = db.get_image(get_db(), job_id)
        if row is None:
            abort(404)
        etag = f'"{row["pixel_sha"]}"'
        if request.headers.get("If-None-Match") == etag:
            return Response(status=304, headers={"ETag": etag})
        return Response(
            row["data"],
            mimetype="image/png",
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )

    # ------------------------------------------------------------------
    # JSON API: lines / boxes / decisions
    # ------------------------------------------------------------------
    @app.get("/api/jobs/<int:job_id>")
    def api_job(job_id):
        return jsonify(_json_state(job_state(job_id)))

    @app.post("/api/jobs/<int:job_id>/lines")
    def api_set_lines(job_id):
        load_job_or_404(job_id)
        payload = request.get_json(silent=True) or {}
        try:
            horizontal, vertical = layout.normalize_layout(
                payload.get("horizontal", []), payload.get("vertical", [])
            )
        except layout.LayoutError as error:
            # Invalid lines: keep the previous layout and its assignments.
            return jsonify({
                "ok": False,
                "error": error.message,
                "details": error.details,
            }), 400
        db.set_lines(get_db(), job_id, horizontal, vertical)
        # Annotations are keyed by cell position and carry the crop they were
        # entered for.  Records of cells that no longer exist are kept (they
        # may become current again if the lines are restored); every visible
        # cell is revalidated by the next state: same crop and pixels keep
        # the text, anything else is reported as needing a re-entry.
        return jsonify(_json_state(job_state(job_id)))

    @app.post("/api/jobs/<int:job_id>/suggest-lines")
    def api_suggest_lines(job_id):
        load_job_or_404(job_id)
        boxes = db.get_boxes(get_db(), job_id)
        horizontal, vertical = _suggest_lines(boxes)
        return jsonify({"ok": True, "horizontal": horizontal, "vertical": vertical})

    @app.post("/api/jobs/<int:job_id>/decisions")
    def api_set_decision(job_id):
        load_job_or_404(job_id)
        payload = request.get_json(silent=True) or {}
        boxes = db.get_boxes(get_db(), job_id)
        box = next((item for item in boxes if item["id"] == payload.get("box_id")), None)
        if box is None:
            return jsonify({"ok": False, "error": "文字框不存在"}), 404
        state = job_state(job_id)
        if not state["grid_valid"]:
            return jsonify({"ok": False, "error": state["invalid"], "details": []}), 409
        grid = layout.Grid(state["horizontal"], state["vertical"])
        item = next(entry for entry in state["boxes"] if entry["box_id"] == box["id"])
        if item["status"] not in ("pending", "stale"):
            return jsonify({
                "ok": False,
                "error": "该文字框已完整落在一格内，无需人工归位",
                "details": [],
            }), 409
        try:
            decision = layout.make_decision(
                grid, item, payload.get("kind"), payload.get("target_cell")
            )
        except layout.LayoutError as error:
            return jsonify({"ok": False, "error": error.message,
                            "details": error.details}), 400
        db.set_decision(get_db(), job_id, box["id"], decision["kind"],
                        decision["target_cell"], decision["overlap_cells"])
        return jsonify(_json_state(job_state(job_id)))

    @app.delete("/api/jobs/<int:job_id>/decisions/<int:box_id>")
    def api_clear_decision(job_id, box_id):
        load_job_or_404(job_id)
        db.clear_decision(get_db(), job_id, box_id)
        return jsonify(_json_state(job_state(job_id)))

    # ------------------------------------------------------------------
    # JSON API: cell crops and transcriptions
    # ------------------------------------------------------------------
    @app.get("/api/jobs/<int:job_id>/cells/<int:row>/<int:col>")
    def api_cell(job_id, row, col):
        load_job_or_404(job_id)
        try:
            _grid, image, rect, crop, problem = _crop_context(
                get_db(), job_id, row, col)
        except layout.LayoutError as error:
            return jsonify({"ok": False, "error": error.message,
                            "details": error.details}), 409
        cell = _cell_entry(job_id, row, col)
        image_obj = (_load_cached_image(get_db(), job_id, image["pixel_sha"])
                     if problem is None else None)
        return jsonify({
            "ok": True,
            "row": row,
            "col": col,
            "column": layout.COLUMNS[col],
            "column_label": layout.COLUMN_LABELS[layout.COLUMNS[col]],
            "rect": list(rect),
            "crop_rect": list(crop),
            "crop_key": layout.pixel_key(crop),
            "crop_sha": (imaging.cached_crop_sha(image["pixel_sha"], image_obj,
                                                 crop)
                         if image_obj is not None else ""),
            "annotatable": problem is None,
            "issue": problem,
            "annotation_state": cell["annotation_state"] if cell else "none",
            "text": cell["text"] if cell else "",
            "stored_text": cell["stored_text"] if cell else "",
            "previous_text": (cell["stored_text"]
                              if cell and cell["annotation_state"] == "stale"
                              else ""),
            "image": imaging.summary(image),
        })

    @app.get("/api/jobs/<int:job_id>/cells/<int:row>/<int:col>/crop.png")
    def api_cell_crop(job_id, row, col):
        load_job_or_404(job_id)
        try:
            _grid, image, _rect, crop, problem = _crop_context(
                get_db(), job_id, row, col)
        except layout.LayoutError as error:
            abort(409, description=error.message)
        if problem is not None:
            abort(409, description=problem)
        image_obj = _load_cached_image(get_db(), job_id, image["pixel_sha"])
        data = imaging.crop_png(image_obj, crop)
        return Response(
            data,
            mimetype="image/png",
            headers={
                "X-Crop-Key": layout.pixel_key(crop),
                "X-Crop-Sha": imaging.cached_crop_sha(
                    image["pixel_sha"], image_obj, crop),
                "Cache-Control": "no-store",
            },
        )

    @app.post("/api/jobs/<int:job_id>/cells/<int:row>/<int:col>/annotation")
    def api_set_annotation(job_id, row, col):
        load_job_or_404(job_id)
        payload = request.get_json(silent=True) or {}
        try:
            _grid, image, _rect, crop, problem = _crop_context(
                get_db(), job_id, row, col)
        except layout.LayoutError as error:
            return jsonify({"ok": False, "error": error.message,
                            "details": error.details}), 409
        if problem is not None:
            return jsonify({"ok": False, "error": problem, "details": []}), 409
        image_obj = _load_cached_image(get_db(), job_id, image["pixel_sha"])
        key = layout.pixel_key(crop)
        current_sha = imaging.cached_crop_sha(image["pixel_sha"], image_obj, crop)
        item = {
            "annotatable": True,
            "crop_key": key,
            "preview_hash": current_sha,
        }
        try:
            annotation = layout.make_annotation(
                item, str(payload.get("crop_key") or ""),
                str(payload.get("text") or ""),
                str(payload.get("crop_sha") or ""))
        except layout.LayoutError as error:
            return jsonify({"ok": False, "error": error.message,
                            "details": error.details}), 409
        db.set_annotation(get_db(), job_id, annotation["crop_key"], row, col,
                          image["pixel_sha"], annotation["pixel_hash"],
                          annotation["text"])
        return jsonify(_json_state(job_state(job_id)))

    @app.delete("/api/jobs/<int:job_id>/cells/<int:row>/<int:col>/annotation")
    def api_clear_annotation(job_id, row, col):
        load_job_or_404(job_id)
        try:
            _grid, _image, _rect, crop, _problem = _crop_context(
                get_db(), job_id, row, col)
        except layout.LayoutError as error:
            return jsonify({"ok": False, "error": error.message,
                            "details": error.details}), 409
        db.clear_annotation(get_db(), job_id, layout.pixel_key(crop))
        return jsonify(_json_state(job_state(job_id)))

    # ------------------------------------------------------------------
    # Export: price-list CSV (unchanged) and review ZIP
    # ------------------------------------------------------------------
    @app.get("/jobs/<int:job_id>/export.csv")
    def export_csv(job_id):
        state = job_state(job_id)
        if not state["grid_valid"]:
            abort(409, description=state["invalid"])
        if state["pending"] > 0:
            abort(409, description=f"还有 {state['pending']} 个文字框待核对，不能下载")
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(["品名", "规格", "批发价"])
        for row in state["rows"]:
            writer.writerow([row["name"], row["spec"], row["price"]])
        data = "﻿" + buffer.getvalue()
        name = Path(state["job"]["filename"]).stem or "pricelist"
        return Response(
            data,
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition":
                    f"attachment; filename*=UTF-8''{_quote_filename(name + '-价目表.csv')}"
            },
        )

    @app.get("/jobs/<int:job_id>/export-pack.zip")
    def export_pack(job_id):
        try:
            payload, name = _build_review_pack(get_db(), job_id)
        except _PackError as error:
            abort(error.status, description=error.message)
        return Response(
            payload,
            mimetype="application/zip",
            headers={
                "Content-Disposition":
                    f"attachment; filename*=UTF-8''{_quote_filename(name + '-核对包.zip')}",
                "Cache-Control": "no-store",
            },
        )

    @app.errorhandler(413)
    def too_large(_error):
        flash("文件过大（CSV 上限 10MB，原图 PNG 上限 40MB）", "error")
        # A rejected replacement image must not cost the user their page or
        # annotations: send them back to the job they came from.
        referrer = request.referrer or ""
        match = re.search(r"/jobs/(\d+)(?:[/?#]|$)", referrer)
        if match:
            flash("换图失败，已保留原图和全部标注", "warning")
            return redirect(url_for("job_view", job_id=int(match.group(1)))), 303
        return redirect(url_for("index")), 303

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("error.html", code=404, message="找不到该任务"), 404

    @app.errorhandler(409)
    def conflict(error):
        return render_template("error.html", code=409,
                               message=getattr(error, "description", "操作被拒绝")), 409

    # ------------------------------------------------------------------
    # State helpers needing the per-request connection
    # ------------------------------------------------------------------
    def _cell_entry(job_id, row, col):
        return next((cell for cell in job_state(job_id)["cells"]
                     if cell["row"] == row and cell["col"] == col), None)

    # Test hook: clear the decoded-image caches between app instances.
    app.extensions["imaging"] = imaging

    return app


def _json_state(state):
    job = state["job"]
    return {
        "ok": True,
        "job": {"id": job["id"], "filename": job["filename"]},
        "boxes": state["boxes"],
        "horizontal": state["horizontal"],
        "vertical": state["vertical"],
        "grid_valid": state["grid_valid"],
        "invalid": state["invalid"],
        "pending": state["pending"],
        "rows": state["rows"],
        "status_counts": state["status_counts"],
        "can_export": state["can_export"],
        "cells": state["cells"],
        "image": state.get("image"),
        "annotated_count": state.get("annotated_count", 0),
        "stale_annotation_count": state.get("stale_annotation_count", 0),
        "packable_count": state.get("packable_count", 0),
        "can_pack": state.get("can_pack", False),
    }


def _quote_filename(name):
    return quote(name)


def _cell_file_name(row, col):
    return f"r{row + 1:02d}-c{col + 1}.png"


def _build_review_pack(connection, job_id):
    """Snapshot one task state and build the review ZIP from it.

    All reads happen inside one SQLite savepoint, so an image replacement,
    line edit or decision committed while the ZIP is being assembled cannot
    mix two states inside one pack.  The snapshot's rows and image BLOB are
    read before the savepoint closes; packing then uses only those copies.
    """
    connection.execute("SAVEPOINT pack_snapshot")
    try:
        job = db.get_job(connection, job_id)
        if job is None:
            raise _PackError("找不到该任务", 404)
        boxes = db.get_boxes(connection, job_id)
        horizontal, vertical = db.get_lines(connection, job_id)
        image = db.get_image(connection, job_id)
        annotations = {record["crop_key"]: record
                       for record in db.get_annotations(connection, job_id)}
        decisions = db.get_decisions(connection, job_id)
    finally:
        connection.execute("ROLLBACK TO pack_snapshot")
        connection.execute("RELEASE pack_snapshot")

    if image is None:
        raise _PackError("尚未上传原图，无法打包裁片", 409)
    if len(vertical) != 4 or len(horizontal) < 2:
        raise _PackError("格线无效，无法确定格子", 409)

    grid = layout.Grid(horizontal, vertical)
    evaluated = layout.evaluate(grid, boxes, decisions)
    image_bytes = image["data"]
    image_obj = imaging.cached_image(image["pixel_sha"], lambda: image_bytes)

    cells = []
    for row in range(grid.rows):
        for col in range(grid.cols):
            left, top, right, bottom = grid.cell_rect(row, col)
            crop = layout.pixel_rect((left, top, right, bottom))
            if layout.crop_problem(crop, image["width"], image["height"]):
                continue
            record = annotations.get(layout.pixel_key(crop))
            current_sha = imaging.cached_crop_sha(image["pixel_sha"],
                                                  image_obj, crop)
            if layout.annotation_state(record, crop, current_sha) != "valid":
                # Never annotated, or the crop range/pixels changed since:
                # the text is kept but must not be packed unseen.
                continue
            overlapping = {
                item["box_id"] for item in evaluated
                if layout.overlap_size(
                    (item["x1"], item["y1"], item["x2"], item["y2"]),
                    (left, top, right, bottom)) > layout.EPS
            }
            # The same selection rule as the page: valid annotation and no
            # area overlap with a box still awaiting review.
            if not layout.select_pack_cells([{
                    "annotation_state": "valid",
                    "overlapping_box_ids": sorted(overlapping),
            }], evaluated):
                continue
            cells.append({
                "row": row, "col": col,
                "column_label": layout.COLUMN_LABELS[layout.COLUMNS[col]],
                "crop": crop,
                "filename": _cell_file_name(row, col),
                "text": record["text"],
                "ocr": layout.ocr_text_for_cell(evaluated, row, col),
            })

    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(PACK_CSV_NAME, _pack_csv(cells))
        for cell in cells:
            archive.writestr(cell["filename"],
                             imaging.crop_png(image_obj, cell["crop"]))
    name = Path(job["filename"]).stem or "pricelist"
    return payload.getvalue(), name


def _pack_csv(cells):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(PACK_COLUMNS)
    for cell in cells:
        left, top, right, bottom = cell["crop"]
        writer.writerow([
            cell["filename"],
            f"{left},{top},{right},{bottom}",
            cell["text"],
            cell["ocr"],
            cell["row"] + 1,
            cell["col"] + 1,
            cell["column_label"],
        ])
    return "﻿" + buffer.getvalue()


def _suggest_lines(boxes):
    """Propose ruling lines from the OCR boxes.

    Vertical: page borders plus two separators chosen so the boxes cluster
    into three columns (splits are only allowed inside empty horizontal gaps).
    Horizontal: page margins plus a separator between adjacent text bands
    that do not overlap vertically.
    """
    if not boxes:
        return [], []
    x1 = min(box["x1"] for box in boxes)
    x2 = max(box["x2"] for box in boxes)
    y1 = min(box["y1"] for box in boxes)
    y2 = max(box["y2"] for box in boxes)

    separators = _column_separators(boxes, x1, x2)
    vertical = sorted({round(x1, 2), round(x2, 2), *separators})
    if len(vertical) != 4 or x2 - x1 <= layout.EPS:
        # Degenerate page (a single point, or no usable x-spread): propose a
        # nominal 1000-unit-wide page instead of duplicate lines.
        left = x1
        step = 1000.0 / 3.0
        vertical = [round(left, 2), round(left + step, 2),
                    round(left + 2 * step, 2), round(left + 1000.0, 2)]

    # Horizontal: group boxes into visual bands first.
    ordered = sorted(boxes, key=lambda box: (box["y1"], box["x1"]))
    bands = []
    for box in ordered:
        placed = False
        for band in bands:
            if layout._same_visual_line(
                {"x1": box["x1"], "y1": box["y1"], "x2": box["x2"], "y2": box["y2"]},
                {"x1": band[0], "y1": band[1], "x2": band[2], "y2": band[3]},
            ):
                band[0] = min(band[0], box["x1"])
                band[1] = min(band[1], box["y1"])
                band[2] = max(band[2], box["x2"])
                band[3] = max(band[3], box["y2"])
                placed = True
                break
        if not placed:
            bands.append([box["x1"], box["y1"], box["x2"], box["y2"]])

    bands.sort(key=lambda band: band[1])
    horizontal = [round(y1, 2), round(y2, 2)]
    for previous, current in zip(bands, bands[1:]):
        if current[1] > previous[3]:
            horizontal.append(round((previous[3] + current[1]) / 2.0, 2))
    # Merge duplicate/near-duplicate lines.
    merged = []
    for value in sorted(horizontal):
        if not merged or abs(value - merged[-1]) > layout.EPS:
            merged.append(value)
    if len(merged) < 2:
        # A single point (or no vertical spread) still needs a page height.
        merged = [round(y1, 2), round(y1 + 1000.0, 2)]
    return merged, vertical


def _column_separators(boxes, low, high):
    """Two x separators that split the boxes into three column clusters.

    Splits are restricted to gaps between the boxes' x-spans, so no box is
    ever cut by a suggested separator.  The pair that minimises within-column
    spread (with a heavy penalty for crossing a box) wins; if the boxes do not
    form three clusters, equal thirds of the page width are used.
    """
    spans = sorted((box["x1"], box["x2"], (box["x1"] + box["x2"]) / 2.0)
                   for box in boxes)
    gaps = [index for index in range(len(spans) - 1)
            if spans[index + 1][0] - spans[index][1] > 0]
    best = None
    for first in gaps:
        for second in gaps:
            if second <= first:
                continue
            groups = [spans[:first + 1], spans[first + 1:second + 1], spans[second + 1:]]
            if any(not group for group in groups):
                continue
            split_a = (spans[first][1] + spans[first + 1][0]) / 2.0
            split_b = (spans[second][1] + spans[second + 1][0]) / 2.0
            score = 0.0
            for group in groups:
                centre = sum(entry[2] for entry in group) / len(group)
                score += sum((entry[2] - centre) ** 2 for entry in group)
                for start, end, _mid in group:
                    if start < split_a < end or start < split_b < end:
                        score += 1e9
            if best is None or score < best[0]:
                best = (score, split_a, split_b)
    if best is None:
        step = (high - low) / 3.0
        return [round(low + step, 2), round(low + 2 * step, 2)]
    separators = sorted({
        round(value, 2) for value in (best[1], best[2])
        if low + layout.EPS < value < high - layout.EPS
    })
    if len(separators) != 2:
        step = (high - low) / 3.0
        return [round(low + step, 2), round(low + 2 * step, 2)]
    return separators
