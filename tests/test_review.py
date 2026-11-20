import io
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image  # noqa: E402

from pricing import create_app, imaging, layout  # noqa: E402

SAMPLE = """框号,文字,x1,y1,x2,y2
1,白砂糖,10,10,90,40
2,一级,110,10,190,40
3,5.00,210,10,290,40
4,红糖,10,110,90,140
5,1.20,210,110,290,140
6,跨格,90,10,110,40
7,出界,400,400,450,430
"""

LINES = {"horizontal": [0, 100, 200, 300], "vertical": [0, 100, 200, 300]}


def page_png(width=400, height=400, color=(238, 231, 216), mode="RGB"):
    buffer = io.BytesIO()
    Image.new(mode, (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def strip_png(width=400, height=400):
    """PNG with a distinct pixel pattern, for replacement tests."""
    image = Image.new("RGB", (width, height), (238, 231, 216))
    for x in range(0, width, 2):
        for y in range(0, height, 2):
            image.putpixel((x, y), (20, 20, 20))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class AppCase(unittest.TestCase):
    def setUp(self):
        imaging.clear_caches()
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.sqlite3")
        self.app = create_app({
            "TESTING": True,
            "DATABASE": self.db_path,
            "SECRET_KEY": "test",
        })
        self.client = self.app.test_client()
        self.job = self.upload()

    def tearDown(self):
        imaging.clear_caches()
        self.tmp.cleanup()

    def upload(self, body=SAMPLE, filename="page.csv"):
        response = self.client.post(
            "/upload",
            data={"file": (io.BytesIO(body.encode("utf-8")), filename)},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 302)
        return int(response.headers["Location"].rstrip("/").split("/")[-1])

    def upload_image(self, data=None, filename="page.png"):
        return self.client.post(
            f"/jobs/{self.job}/image",
            data={"file": (io.BytesIO(data if data is not None else page_png()),
                          filename)},
            content_type="multipart/form-data",
        )

    def set_lines(self, horizontal=None, vertical=None):
        return self.client.post(
            f"/api/jobs/{self.job}/lines",
            json={
                "horizontal": horizontal or LINES["horizontal"],
                "vertical": vertical or LINES["vertical"],
            },
        )

    def state(self):
        response = self.client.get(f"/api/jobs/{self.job}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def resolve_all(self):
        state = self.state()
        for box in state["boxes"]:
            if box["status"] in ("pending", "stale"):
                kind = "cell" if box["candidates"] else "exclude"
                response = self.client.post(
                    f"/api/jobs/{self.job}/decisions",
                    json={
                        "box_id": box["box_id"],
                        "kind": kind,
                        "target_cell": (box["candidates"][0]["key"]
                                        if kind == "cell" else None),
                    },
                )
                self.assertEqual(response.status_code, 200)

    def cell_info(self, row, col):
        response = self.client.get(
            f"/api/jobs/{self.job}/cells/{row}/{col}")
        self.assertEqual(response.status_code, 200, response.data)
        return response.get_json()

    def annotate(self, row, col, text):
        info = self.cell_info(row, col)
        return self.client.post(
            f"/api/jobs/{self.job}/cells/{row}/{col}/annotation",
            json={"crop_key": info["crop_key"],
                  "crop_sha": info["crop_sha"], "text": text},
        )

    def pack(self):
        return self.client.get(f"/jobs/{self.job}/export-pack.zip")

    def pack_rows(self, response):
        archive = zipfile.ZipFile(io.BytesIO(response.data))
        text = archive.read("核对.csv").decode("utf-8-sig")
        lines = [line for line in text.splitlines() if line.strip()]
        header = lines[0].split(",")
        rows = []
        import csv as csv_module
        for row in csv_module.reader(lines[1:]):
            rows.append(dict(zip(header, row)))
        return archive, rows


class ImageUploadTests(AppCase):
    def setUp(self):
        super().setUp()
        self.set_lines()

    def test_upload_stores_canonical_png_and_size(self):
        response = self.upload_image()
        self.assertEqual(response.status_code, 302)
        state = self.state()
        self.assertEqual(state["image"]["width"], 400)
        self.assertEqual(state["image"]["height"], 400)
        self.assertEqual(state["image"]["mode"], "RGB")
        # The original pixels survive the canonical re-encode.
        served = self.client.get(f"/jobs/{self.job}/image.png")
        self.assertEqual(served.mimetype, "image/png")
        decoded = imaging.load(served.data)
        self.assertEqual(decoded.size, (400, 400))
        expected = Image.open(io.BytesIO(page_png())).convert("RGB").tobytes()
        self.assertEqual(decoded.tobytes(), expected)

    def test_rejects_non_png_and_keeps_previous_image(self):
        self.upload_image()
        before = self.state()
        response = self.upload_image(b"not a png", filename="page.jpg")
        self.assertEqual(response.status_code, 302)
        after = self.state()
        self.assertEqual(before["image"], after["image"])
        page = self.client.get(f"/jobs/{self.job}", follow_redirects=True)
        self.assertIn("换图失败".encode("utf-8"), page.data)

    def test_rejects_corrupt_png_and_keeps_annotations(self):
        self.upload_image()
        self.annotate(0, 0, "纸面原文")
        before = self.state()
        self.upload_image(b"\x89PNG\r\n\x1a\nbroken")
        after = self.state()
        self.assertEqual(before["image"]["pixel_sha"],
                         after["image"]["pixel_sha"])
        self.assertEqual(after["cells"][0]["annotation_state"], "valid")
        self.assertEqual(after["cells"][0]["text"], "纸面原文")

    def test_crop_endpoint_returns_rounded_rectangle(self):
        self.upload_image()
        response = self.client.get(f"/api/jobs/{self.job}/cells/0/0/crop.png")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Crop-Key"], "0|0|100|100")
        crop = imaging.load(response.data)
        self.assertEqual(crop.size, (100, 100))

    def test_rounding_uses_half_up(self):
        self.upload_image()
        # A vertical line at 100.5 rounds to pixel 101 (half-up), not 100.
        self.set_lines(vertical=[0, 100.5, 200, 300])
        info = self.cell_info(0, 0)
        self.assertEqual(info["crop_key"], "0|0|101|100")
        crop = self.client.get(f"/api/jobs/{self.job}/cells/0/0/crop.png")
        self.assertEqual(imaging.load(crop.data).size, (101, 100))

    def test_cell_outside_image_is_not_annotatable(self):
        self.upload_image(page_png(width=150, height=150))
        state = self.state()
        cell = next(item for item in state["cells"]
                    if item["row"] == 0 and item["col"] == 1)
        self.assertFalse(cell["annotatable"])
        self.assertIn("越出原图边界", cell["issue"])
        response = self.annotate(0, 1, "x")
        self.assertEqual(response.status_code, 409)
        crop = self.client.get(f"/api/jobs/{self.job}/cells/0/1/crop.png")
        self.assertEqual(crop.status_code, 409)

    def test_empty_rounded_cell_is_not_annotatable(self):
        self.upload_image()
        self.set_lines(vertical=[0, 0.2, 200, 300])
        state = self.state()
        cell = next(item for item in state["cells"] if item["col"] == 0)
        self.assertFalse(cell["annotatable"])
        self.assertEqual(cell["crop_key"], "0|0|0|100")
        self.assertIn("没有面积", cell["issue"])

    def test_oversized_upload_is_rejected_and_previous_image_kept(self):
        self.upload_image()
        before = self.state()["image"]
        original_limit = self.app.config["MAX_CONTENT_LENGTH"]
        self.app.config["MAX_CONTENT_LENGTH"] = 64
        try:
            response = self.client.post(
                f"/jobs/{self.job}/image",
                data={"file": (io.BytesIO(page_png()), "page.png")},
                content_type="multipart/form-data",
                headers={"Referer": f"http://localhost/jobs/{self.job}"},
            )
        finally:
            self.app.config["MAX_CONTENT_LENGTH"] = original_limit
        self.assertEqual(response.status_code, 303)
        self.assertIn(f"/jobs/{self.job}", response.headers["Location"])
        self.assertEqual(self.state()["image"], before)

    def test_annotation_without_image_is_refused(self):
        response = self.client.get(f"/api/jobs/{self.job}/cells/0/0")
        self.assertEqual(response.status_code, 409)
        self.assertIn("原图", response.get_json()["error"])


class AnnotationTests(AppCase):
    def setUp(self):
        super().setUp()
        self.set_lines()
        self.upload_image()

    def test_save_and_reload(self):
        response = self.annotate(0, 0, "白砂糖")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["annotated_count"], 1)
        state = self.state()
        cell = next(item for item in state["cells"]
                    if item["row"] == 0 and item["col"] == 0)
        self.assertEqual(cell["annotation_state"], "valid")
        self.assertEqual(cell["text"], "白砂糖")

    def test_mismatched_crop_key_is_refused(self):
        info = self.cell_info(0, 0)
        response = self.client.post(
            f"/api/jobs/{self.job}/cells/0/0/annotation",
            json={"crop_key": "0|0|99|100", "crop_sha": info["crop_sha"],
                  "text": "x"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("重新查看", response.get_json()["error"])
        self.assertEqual(self.state()["annotated_count"], 0)

    def test_mismatched_pixels_are_refused(self):
        info = self.cell_info(0, 0)
        response = self.client.post(
            f"/api/jobs/{self.job}/cells/0/0/annotation",
            json={"crop_key": info["crop_key"], "crop_sha": "0" * 64,
                  "text": "x"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("重新查看", response.get_json()["error"])

    def test_stale_preview_after_line_change_is_refused(self):
        info = self.cell_info(0, 0)
        self.set_lines(vertical=[0, 120, 200, 300])
        response = self.client.post(
            f"/api/jobs/{self.job}/cells/0/0/annotation",
            json={"crop_key": info["crop_key"], "crop_sha": info["crop_sha"],
                  "text": "旧裁片"},
        )
        self.assertEqual(response.status_code, 409)

    def test_line_change_marks_annotation_stale(self):
        self.annotate(0, 0, "白砂糖")
        self.set_lines(vertical=[0, 120, 200, 300])
        state = self.state()
        cell = next(item for item in state["cells"]
                    if item["row"] == 0 and item["col"] == 0)
        self.assertEqual(cell["annotation_state"], "stale")
        self.assertEqual(cell["text"], "")
        self.assertEqual(cell["stored_text"], "白砂糖")
        self.assertEqual(state["stale_annotation_count"], 1)

    def test_unrelated_line_change_keeps_annotation(self):
        self.annotate(0, 0, "白砂糖")
        # Split the last grid row: row 0's cells keep their boundaries.
        self.set_lines(horizontal=[0, 100, 200, 250, 300])
        state = self.state()
        cell = next(item for item in state["cells"]
                    if item["row"] == 0 and item["col"] == 0)
        self.assertEqual(cell["annotation_state"], "valid")
        self.assertEqual(cell["text"], "白砂糖")

    def test_restoring_lines_revalidates_annotation(self):
        self.annotate(0, 0, "白砂糖")
        self.set_lines(vertical=[0, 120, 200, 300])
        self.set_lines(vertical=[0, 100, 200, 300])
        cell = next(item for item in self.state()["cells"]
                    if item["row"] == 0 and item["col"] == 0)
        self.assertEqual(cell["annotation_state"], "valid")

    def test_replacing_image_with_different_pixels_marks_stale(self):
        self.annotate(0, 0, "纸面原文")
        self.upload_image(strip_png())
        state = self.state()
        cell = next(item for item in state["cells"]
                    if item["row"] == 0 and item["col"] == 0)
        self.assertEqual(cell["annotation_state"], "stale")
        # A crop that is byte-identical under the new image stays valid.
        plain = next(item for item in state["cells"]
                     if item["row"] == 1 and item["col"] == 2)
        self.assertEqual(plain["annotation_state"], "none")

    def test_same_pixels_saved_differently_keep_annotation(self):
        self.annotate(0, 0, "纸面原文")
        # Re-encode the same pixels with different PNG metadata.
        image = Image.open(io.BytesIO(page_png()))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", compress_level=9)
        self.upload_image(buffer.getvalue())
        cell = next(item for item in self.state()["cells"]
                    if item["row"] == 0 and item["col"] == 0)
        self.assertEqual(cell["annotation_state"], "valid")

    def test_inserting_a_row_line_above_keeps_annotations(self):
        self.annotate(0, 0, "白砂糖")
        self.annotate(1, 2, "1.20")
        # A new line at y=50 splits the first row; the crops of everything
        # below it are unchanged, so their text must survive the shift in
        # row indices.
        self.set_lines(horizontal=[0, 50, 100, 200, 300])
        state = self.state()
        kept = {(cell["row"], cell["col"]): cell for cell in state["cells"]}
        self.assertEqual(kept[(0, 0)]["annotation_state"], "stale")
        self.assertEqual(kept[(0, 0)]["stored_text"], "白砂糖")
        self.assertEqual(kept[(2, 2)]["annotation_state"], "valid")
        self.assertEqual(kept[(2, 2)]["text"], "1.20")
        self.assertEqual(state["annotated_count"], 1)

    def test_clear_annotation(self):
        self.annotate(0, 0, "白砂糖")
        response = self.client.delete(
            f"/api/jobs/{self.job}/cells/0/0/annotation")
        self.assertEqual(response.status_code, 200)
        cell = next(item for item in response.get_json()["cells"]
                    if item["row"] == 0 and item["col"] == 0)
        self.assertEqual(cell["annotation_state"], "none")
        self.assertEqual(cell["text"], "")


class PackTests(AppCase):
    def setUp(self):
        super().setUp()
        self.set_lines()
        self.upload_image()

    def test_pack_requires_an_image(self):
        imaging.clear_caches()
        other = self.upload(filename="other.csv")
        response = self.client.get(f"/jobs/{other}/export-pack.zip")
        self.assertEqual(response.status_code, 409)

    def test_pack_contains_png_and_csv_row_per_png(self):
        self.resolve_all()
        self.annotate(0, 0, "白砂糖")
        self.annotate(1, 2, "1.20")
        response = self.pack()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/zip")
        archive, rows = self.pack_rows(response)
        names = archive.namelist()
        self.assertIn("核对.csv", names)
        pngs = sorted(name for name in names if name.endswith(".png"))
        self.assertEqual(len(pngs), 2)
        self.assertEqual(sorted(row["文件名"] for row in rows), pngs)
        row = next(item for item in rows if item["文件名"] == "r01-c1.png")
        self.assertEqual(row["原图裁切范围"], "0,0,100,100")
        self.assertEqual(row["人工原文"], "白砂糖")
        # The straddling box 6 is resolved into this cell, so the OCR text
        # follows the same placement rules as the price-list CSV.
        self.assertEqual(row["OCR文字"], "白砂糖跨格")
        self.assertEqual(row["列名"], "品名")
        crop = imaging.load(archive.read("r01-c1.png"))
        self.assertEqual(crop.size, (100, 100))

    def test_pack_skips_cells_overlapping_pending_boxes(self):
        # Box 6 straddles cells (0,0) and (0,1) and is still pending.
        self.annotate(0, 0, "甲")
        self.annotate(0, 2, "丙")
        state = self.state()
        self.assertGreater(state["pending"], 0)
        response = self.pack()
        self.assertEqual(response.status_code, 200)
        _archive, rows = self.pack_rows(response)
        self.assertEqual([row["人工原文"] for row in rows], ["丙"])

    def test_pack_skips_stale_annotations(self):
        self.annotate(0, 0, "甲")
        self.set_lines(vertical=[0, 120, 200, 300])
        response = self.pack()
        self.assertEqual(response.status_code, 200)
        _archive, rows = self.pack_rows(response)
        self.assertEqual(rows, [])

    def test_pack_skips_cells_outside_the_image(self):
        imaging.clear_caches()
        other = self.upload(filename="second.csv")
        self.set_lines()
        self.client.post(
            f"/jobs/{other}/image",
            data={"file": (io.BytesIO(page_png(width=150, height=150)),
                           "small.png")},
            content_type="multipart/form-data",
        )
        # Cell (0,1) needs x up to 200 > 150 and cannot be cut.
        response = self.client.get(f"/jobs/{other}/export-pack.zip")
        self.assertEqual(response.status_code, 200)
        archive, rows = self.pack_rows(response)
        self.assertEqual(rows, [])

    def test_ocr_text_uses_reading_order_and_containment(self):
        # Two OCR boxes in the same cell are concatenated in reading order.
        body = """框号,文字,x1,y1,x2,y2
1,上,10,10,80,30
2,下,10,40,80,60
3,跨,95,10,105,60
"""
        other = self.upload(body, filename="order.csv")
        self.client.post(f"/api/jobs/{other}/lines",
                         json={"horizontal": [0, 100, 200, 300],
                               "vertical": [0, 100, 200, 300]})
        self.client.post(
            f"/jobs/{other}/image",
            data={"file": (io.BytesIO(page_png()), "page.png")},
            content_type="multipart/form-data",
        )
        # Straddling box 3 must be resolved (here: excluded) before the cell
        # can be packed.
        state = self.client.get(f"/api/jobs/{other}").get_json()
        straddle = next(item for item in state["boxes"]
                        if item["box_ref"] == "3")
        self.client.post(f"/api/jobs/{other}/decisions",
                         json={"box_id": straddle["box_id"], "kind": "exclude"})
        info = self.client.get(f"/api/jobs/{other}/cells/0/0").get_json()
        cell = self.client.post(
            f"/api/jobs/{other}/cells/0/0/annotation",
            json={"crop_key": info["crop_key"], "crop_sha": info["crop_sha"],
                  "text": "上下"},
        )
        self.assertEqual(cell.status_code, 200)
        response = self.client.get(f"/jobs/{other}/export-pack.zip")
        _archive, rows = self.pack_rows(response)
        self.assertEqual(rows[0]["OCR文字"], "上下")
        self.assertNotIn("跨", rows[0]["OCR文字"])

    def test_pack_csv_is_bom_utf8_with_header(self):
        self.resolve_all()
        self.annotate(0, 0, "白砂糖")
        archive, _rows = self.pack_rows(self.pack())
        raw = archive.read("核对.csv")
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        header = raw[3:].decode("utf-8").splitlines()[0]
        self.assertEqual(header, "文件名,原图裁切范围,人工原文,OCR文字,行,列,列名")

    def test_pack_filename_is_utf8_encoded(self):
        self.resolve_all()
        self.annotate(0, 0, "白砂糖")
        response = self.pack()
        disposition = response.headers["Content-Disposition"]
        self.assertIn("filename*=UTF-8''", disposition)
        self.assertIn("%E6%A0%B8%E5%AF%B9%E5%8C%85", disposition)

    def test_pack_reflects_one_snapshot(self):
        self.resolve_all()
        self.annotate(0, 0, "甲")
        self.annotate(1, 1, "乙")
        response = self.pack()
        self.assertEqual(response.status_code, 200)
        archive, rows = self.pack_rows(response)
        # Every packed PNG matches the rectangle and pixels its CSV row names.
        image = imaging.load(self.client.get(f"/jobs/{self.job}/image.png").data)
        for row in rows:
            left, top, right, bottom = (
                int(value) for value in row["原图裁切范围"].split(","))
            expected = imaging.load(archive.read(row["文件名"]))
            self.assertEqual(expected.size, (right - left, bottom - top))
            self.assertEqual(expected.tobytes(),
                             image.crop((left, top, right, bottom)).tobytes())

    def test_pack_uses_snapshot_taken_before_concurrent_edit(self):
        self.resolve_all()
        self.annotate(0, 0, "甲")
        self.annotate(1, 1, "乙")
        from pricing import db as db_module

        original = db_module.get_annotations
        changed = {"done": False}

        def racing_get_annotations(connection, job_id):
            # A different connection commits a line change and a new
            # annotation while the packer's snapshot is already open.
            if not changed["done"]:
                changed["done"] = True
                other = db_module.connect(self.db_path)
                try:
                    db_module.set_lines(other, job_id, [0, 100, 200, 300],
                                        [0, 120, 200, 300])
                    info = self.cell_info(0, 0)
                    db_module.set_annotation(other, job_id, 0, 0,
                                             info["crop_key"], "", "racing",
                                             "竞态")
                finally:
                    other.close()
            return original(connection, job_id)

        db_module.get_annotations = racing_get_annotations
        try:
            response = self.pack()
        finally:
            db_module.get_annotations = original
        self.assertEqual(response.status_code, 200)
        archive, rows = self.pack_rows(response)
        # The pack reflects the pre-race state: both old cells with their
        # original text and rectangles, no "racing" record.
        self.assertEqual([row["人工原文"] for row in rows], ["甲", "乙"])
        self.assertEqual([row["原图裁切范围"] for row in rows],
                         ["0,0,100,100", "100,100,200,200"])
        self.assertNotIn("racing", archive.namelist())

    def test_export_csv_still_works_with_image_and_annotations(self):
        self.resolve_all()
        self.annotate(0, 0, "白砂糖")
        response = self.client.get(f"/jobs/{self.job}/export.csv")
        self.assertEqual(response.status_code, 200)
        lines = response.data.decode("utf-8-sig").splitlines()
        self.assertEqual(lines[0], "品名,规格,批发价")
        # The price-list CSV is compiled from OCR boxes only; annotations do
        # not alter it.
        self.assertEqual([row["name"] for row in self.state()["rows"]],
                         [line.split(",")[0] for line in lines[1:]])


class PureAnnotationTests(unittest.TestCase):
    def setUp(self):
        self.grid = layout.Grid([0, 100, 200], [0, 100, 200, 300])

    def test_pixel_rect_rounds_half_up(self):
        self.assertEqual(layout.pixel_rect((0.4, 0.5, 99.5, 100.49)),
                         (0, 1, 100, 100))

    def test_crop_problem_reasons(self):
        self.assertIsNone(layout.crop_problem((0, 0, 100, 100), 400, 400))
        self.assertIn("没有面积", layout.crop_problem((10, 10, 10, 50), 400, 400))
        self.assertIn("越出", layout.crop_problem((0, 0, 401, 100), 400, 400))
        self.assertIn("原图", layout.crop_problem((0, 0, 100, 100), 0, 0))

    def test_annotation_state(self):
        record = {"crop_key": "0|0|100|100", "pixel_hash": "px"}
        self.assertEqual(layout.annotation_state(None, (0, 0, 100, 100),
                                                 "px"), "none")
        self.assertEqual(layout.annotation_state(record, (0, 0, 100, 100),
                                                 "px"), "valid")
        self.assertEqual(layout.annotation_state(record, (0, 0, 101, 100),
                                                 "px"), "stale")
        self.assertEqual(layout.annotation_state(record, (0, 0, 100, 100),
                                                 "px2"), "stale")

    def test_make_annotation_rejects_changed_crop(self):
        item = {"annotatable": True, "crop_key": "0|0|100|100",
                "preview_hash": "px"}
        with self.assertRaises(layout.LayoutError):
            layout.make_annotation(item, "0|0|99|100", "x", "px")
        with self.assertRaises(layout.LayoutError):
            layout.make_annotation(item, "0|0|100|100", "x", "other")
        decision = layout.make_annotation(item, "0|0|100|100", " 原文 ", "px")
        self.assertEqual(decision["text"], "原文")

    def test_make_annotation_rejects_unannotatable_cell(self):
        item = {"annotatable": False, "issue": "越出边界"}
        with self.assertRaises(layout.LayoutError):
            layout.make_annotation(item, "0|0|1|1", "x", "px")

    def test_ocr_text_uses_placement_rules(self):
        grid = layout.Grid([0, 100, 200], [0, 100, 200, 300])
        boxes = [
            dict(id=1, box_ref="1", text="上", x1=10, y1=10, x2=80, y2=30),
            dict(id=2, box_ref="2", text="下", x1=10, y1=40, x2=80, y2=60),
            dict(id=3, box_ref="3", text="跨", x1=95, y1=10, x2=105, y2=60),
            dict(id=4, box_ref="4", text="排", x1=10, y1=70, x2=90, y2=90),
        ]
        decisions = {
            3: {"kind": "cell", "target_cell": grid.cell_key(0, 0),
                "overlap_cells": grid.overlapping_keys((95, 10, 105, 60))},
            4: {"kind": "exclude", "target_cell": "", "overlap_cells": []},
        }
        evaluated = layout.evaluate(grid, boxes, decisions)
        self.assertEqual(layout.ocr_text_for_cell(evaluated, 0, 0), "上下跨")
        # Excluded text is not part of any cell.
        self.assertEqual(layout.ocr_text_for_cell(evaluated, 0, 1), "")

    def test_select_pack_cells(self):
        cells = [
            {"annotation_state": "valid", "overlapping_box_ids": [1]},
            {"annotation_state": "stale", "overlapping_box_ids": []},
            {"annotation_state": "valid", "overlapping_box_ids": [2]},
        ]
        boxes = [{"box_id": 1, "status": "assigned_auto"},
                 {"box_id": 2, "status": "pending"}]
        selected = layout.select_pack_cells(cells, boxes)
        self.assertEqual(selected, [cells[0]])


if __name__ == "__main__":
    unittest.main()
