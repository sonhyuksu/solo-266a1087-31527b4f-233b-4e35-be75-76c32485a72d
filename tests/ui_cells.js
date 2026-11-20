// Headless check of the OCR-review surface: page image upload, cell selection,
// crop preview, annotation validation and the review ZIP.  Requires a live
// server.  Usage: node tests/ui_cells.js <baseUrl>
const { JSDOM } = require("jsdom");

const base = process.argv[2] || "http://127.0.0.1:5057";
const CSV = `框号,文字,x1,y1,x2,y2
1,白砂糖,10,10,90,40
2,一级,110,10,190,40
3,5.00,210,10,290,40
4,跨格,90,10,110,40
`;

function assert(condition, message) {
  if (!condition) throw new Error("FAIL: " + message);
  console.log("ok - " + message);
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Minimal RGB PNG (flat colour) built without extra deps.
function makePng(width, height, pixel) {
  return Buffer.from(encodePng(width, height, pixel), "base64");
}

function crc32(buffer) {
  let table = crc32.table;
  if (!table) {
    table = crc32.table = new Int32Array(256);
    for (let n = 0; n < 256; n += 1) {
      let c = n;
      for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      table[n] = c;
    }
  }
  let crc = -1;
  for (let i = 0; i < buffer.length; i += 1) {
    crc = (crc >>> 8) ^ table[(crc ^ buffer[i]) & 0xff];
  }
  return (crc ^ -1) >>> 0;
}

function chunk(type, data) {
  const length = Buffer.alloc(4);
  length.writeUInt32BE(data.length, 0);
  const typed = Buffer.concat([Buffer.from(type, "ascii"), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(typed), 0);
  return Buffer.concat([length, typed, crc]);
}

function encodePng(width, height, pixel) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8;   // bit depth
  ihdr[9] = 2;   // RGB
  const row = Buffer.alloc(1 + width * 3);
  for (let x = 0; x < width; x += 1) {
    row[1 + x * 3] = pixel[0];
    row[2 + x * 3] = pixel[1];
    row[3 + x * 3] = pixel[2];
  }
  const raw = Buffer.concat(Array.from({ length: height }, () => row));
  const zlib = require("zlib");
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", zlib.deflateSync(raw)),
    chunk("IEND", Buffer.alloc(0)),
  ]).toString("base64");
}

async function upload() {
  const form = new FormData();
  form.append("file", new Blob([CSV], { type: "text/csv" }), "page.csv");
  const response = await fetch(`${base}/upload`, { method: "POST", body: form, redirect: "manual" });
  return response.headers.get("location").split("/").pop();
}

async function open(jobId) {
  const page = await fetch(`${base}/jobs/${jobId}`).then((r) => r.text());
  const dom = new JSDOM(page, {
    url: `${base}/jobs/${jobId}`,
    runScripts: "dangerously",
    resources: "usable",
    pretendToBeVisual: true,
  });
  const { window } = dom;
  window.fetch = (url, options) => fetch(new URL(url, base), options);
  window.alert = (message) => { throw new Error("UI alert: " + message); };
  await new Promise((resolve) => window.addEventListener("load", resolve));
  await wait(300);
  return window;
}

const click = (window, node) =>
  node.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));

(async () => {
  const jobId = await upload();
  await fetch(`${base}/api/jobs/${jobId}/lines`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ horizontal: [0, 100, 200, 300], vertical: [0, 100, 200, 300] }),
  });
  const imageForm = new FormData();
  imageForm.append("file", new Blob([makePng(400, 400, [240, 230, 210])], { type: "image/png" }), "page.png");
  await fetch(`${base}/jobs/${jobId}/image`, { method: "POST", body: imageForm, redirect: "manual" });

  const state = await fetch(`${base}/api/jobs/${jobId}`).then((r) => r.json());
  for (const box of state.boxes.filter((b) => b.status === "pending" || b.status === "stale")) {
    await fetch(`${base}/api/jobs/${jobId}/decisions`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        box_id: box.box_id,
        kind: box.candidates.length ? "cell" : "exclude",
        target_cell: box.candidates.length ? box.candidates[0].key : undefined,
      }),
    });
  }

  const window = await open(jobId);
  const doc = window.document;
  const tiles = doc.querySelectorAll("#cell-grid .cell-tile");
  assert(tiles.length === 9, `renders ${tiles.length} cell tiles`);
  assert(doc.getElementById("page-image").getAttribute("href").includes("image.png"),
    "page image is drawn under the grid");

  // Picking a cell loads its crop and offers a transcription field.
  click(window, doc.querySelector('#cell-grid .cell-tile[data-row="0"][data-col="0"]'));
  await wait(500);
  const editor = doc.getElementById("cell-editor");
  assert(editor.querySelector(".crop-preview img"), "cell editor shows the crop");
  assert(editor.querySelector(".crop-preview img").getAttribute("src")
    .includes("/cells/0/0/crop.png"), "crop image comes from the cell endpoint");
  assert(editor.textContent.includes("0|0|100|100"), "editor shows the crop range");

  const textarea = doc.getElementById("cell-text");
  assert(textarea, "editor offers a text field");
  textarea.value = "白砂糖";
  click(window, doc.getElementById("save-annotation"));
  await wait(700);

  const saved = await fetch(`${base}/api/jobs/${jobId}`).then((r) => r.json());
  assert(saved.annotated_count === 1, "annotation saved");
  assert(saved.packable_count === 1, "saved cell is packable");

  const refreshedEditor = doc.getElementById("cell-editor");
  assert(refreshedEditor.textContent.includes("标注有效"), "editor marks the annotation valid");
  const tile = doc.querySelector('#cell-grid .cell-tile[data-row="0"][data-col="0"]');
  assert(tile.classList.contains("valid"), "cell tile turns valid");

  const packLink = doc.getElementById("pack-link");
  assert(packLink.getAttribute("href") === `/jobs/${jobId}/export-pack.zip`,
    "pack link enabled once a cell is packable");

  const zip = await fetch(`${base}/jobs/${jobId}/export-pack.zip`).then((r) => r.arrayBuffer());
  assert(zip.byteLength > 0, "review ZIP downloads");

  // A line edit that moves the crop marks the transcription stale; the panel
  // asks for a re-entry instead of silently reusing it.
  const vertical = doc.getElementById("vertical-input");
  vertical.value = "0, 120, 200, 300";
  vertical.dispatchEvent(new window.Event("input", { bubbles: true }));
  await wait(60);
  click(window, doc.getElementById("apply-lines"));
  await wait(600);
  const afterEdit = await fetch(`${base}/api/jobs/${jobId}`).then((r) => r.json());
  assert(afterEdit.stale_annotation_count === 1, "moved line marks the annotation stale");
  assert(doc.getElementById("cell-editor").textContent.includes("需重标") ||
    doc.getElementById("cell-editor").textContent.includes("重新查看"),
    "editor asks for a re-check after the crop changed");

  // Restoring the lines revalidates the saved transcription.
  vertical.value = "0, 100, 200, 300";
  vertical.dispatchEvent(new window.Event("input", { bubbles: true }));
  await wait(60);
  click(window, doc.getElementById("apply-lines"));
  await wait(600);
  const restored = await fetch(`${base}/api/jobs/${jobId}`).then((r) => r.json());
  assert(restored.annotated_count === 1 && restored.stale_annotation_count === 0,
    "restoring the crop restores the annotation");

  console.log("done");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
