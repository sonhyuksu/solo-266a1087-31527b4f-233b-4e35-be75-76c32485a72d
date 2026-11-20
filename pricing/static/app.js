(function () {
  "use strict";

  const viewer = document.getElementById("viewer");
  if (!viewer) return;

  const jobId = viewer.dataset.jobId;
  const svg = document.getElementById("canvas");
  const gridLayer = document.getElementById("grid-lines");
  const boxLayer = document.getElementById("boxes");
  const hitLayer = document.getElementById("line-hits");
  const inspector = document.getElementById("inspector");
  const verticalInput = document.getElementById("vertical-input");
  const horizontalInput = document.getElementById("horizontal-input");
  const lineError = document.getElementById("line-error");
  const applyButton = document.getElementById("apply-lines");
  const cellGrid = document.getElementById("cell-grid");
  const cellEditor = document.getElementById("cell-editor");
  const cellsSummary = document.getElementById("cells-summary");
  const packLink = document.getElementById("pack-link");
  const SVG_NS = "http://www.w3.org/2000/svg";

  const STATUS_COLORS = {
    assigned_auto: "#2f6b48",
    assigned_manual: "#1f5f8b",
    pending: "#b3261e",
    stale: "#a35a00",
    excluded: "#7a7266",
  };
  const STATUS_LABELS = {
    assigned_auto: "自动归位",
    assigned_manual: "人工归位",
    pending: "待核",
    stale: "待重新确认",
    excluded: "已排除",
  };
  const STATUS_ORDER = ["assigned_auto", "assigned_manual", "pending", "stale", "excluded"];
  const COLUMN_LABELS = { name: "品名", spec: "规格", price: "批发价" };

  let state = null;                 // last applied server state
  let draft = { h: [], v: [] };     // lines currently drawn (may be unapplied)
  let selectedId = null;
  let bounds = { minX: 0, minY: 0, maxX: 1, maxY: 1 };
  let dragging = null;
  let selectedCell = null;          // {row, col} of the cell being annotated
  let cellModal = null;             // {row, col, cropKey, cropSha, ...}
  let pageImageUrl = "";            // server URL for the page image

  // ---------------------------------------------------------------- helpers
  function el(name, attrs) {
    const node = document.createElementNS(SVG_NS, name);
    Object.keys(attrs || {}).forEach(function (key) {
      node.setAttribute(key, attrs[key]);
    });
    return node;
  }

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }

  function num(value) {
    return Math.round(Number(value) * 100) / 100;
  }

  function parseList(value) {
    const matches = String(value || "").match(/[-+]?(?:\d+\.?\d*|\.\d+)/g) || [];
    const values = [];
    matches.map(Number).filter(isFinite).forEach(function (number) {
      if (values.indexOf(number) === -1) values.push(number);
    });
    return values.sort(function (a, b) { return a - b; });
  }

  function request(url, options) {
    return fetch(url, Object.assign({ credentials: "same-origin" }, options || {}))
      .then(function (response) {
        return response.text().then(function (text) {
          let data = {};
          try { data = JSON.parse(text); } catch (e) { data = {}; }
          if (!response.ok || data.ok === false) {
            throw new Error(
              [data.error || ("请求失败（" + response.status + "）")]
                .concat(data.details || []).join("\n")
            );
          }
          return data;
        });
      });
  }

  function fail(error) {
    window.alert(error.message || String(error));
  }

  function draftMatchesState() {
    return draft.h.join(",") === state.horizontal.join(",") &&
           draft.v.join(",") === state.vertical.join(",");
  }

  // ---------------------------------------------------------------- layout
  function computeBounds() {
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    state.boxes.forEach(function (box) {
      minX = Math.min(minX, box.x1); minY = Math.min(minY, box.y1);
      maxX = Math.max(maxX, box.x2); maxY = Math.max(maxY, box.y2);
    });
    if (state.image) {
      minX = Math.min(minX, 0); minY = Math.min(minY, 0);
      maxX = Math.max(maxX, state.image.width);
      maxY = Math.max(maxY, state.image.height);
    }
    draft.h.forEach(function (y) { minY = Math.min(minY, y); maxY = Math.max(maxY, y); });
    draft.v.forEach(function (x) { minX = Math.min(minX, x); maxX = Math.max(maxX, x); });
    if (!isFinite(minX)) { minX = 0; minY = 0; maxX = 800; maxY = 1000; }
    const padX = Math.max((maxX - minX) * 0.05, 10);
    const padY = Math.max((maxY - minY) * 0.05, 10);
    return { minX: minX - padX, minY: minY - padY, maxX: maxX + padX, maxY: maxY + padY };
  }

  function render() {
    bounds = computeBounds();
    const width = Math.max(bounds.maxX - bounds.minX, 1);
    const height = Math.max(bounds.maxY - bounds.minY, 1);
    svg.setAttribute("viewBox", [bounds.minX, bounds.minY, width, height].join(" "));
    svg.setAttribute("width", width);
    svg.setAttribute("height", height);
    svg.style.aspectRatio = width + " / " + height;

    const bg = document.getElementById("page-bg");
    bg.setAttribute("x", bounds.minX);
    bg.setAttribute("y", bounds.minY);
    bg.setAttribute("width", width);
    bg.setAttribute("height", height);

    const pageImage = document.getElementById("page-image");
    if (state.image) {
      const wanted = "/jobs/" + jobId + "/image.png?v=" + encodeURIComponent(
        state.image.pixel_sha || "");
      if (pageImageUrl !== wanted) pageImageUrl = wanted;
      // `href` covers modern browsers; the xlink form covers older SVG.
      pageImage.setAttribute("href", pageImageUrl);
      pageImage.setAttributeNS("http://www.w3.org/1999/xlink", "href",
                               pageImageUrl);
      pageImage.setAttribute("x", 0);
      pageImage.setAttribute("y", 0);
      pageImage.setAttribute("width", state.image.width);
      pageImage.setAttribute("height", state.image.height);
      pageImage.style.display = "";
    } else {
      pageImage.removeAttribute("href");
      pageImage.removeAttributeNS("http://www.w3.org/1999/xlink", "href");
      pageImage.style.display = "none";
    }

    gridLayer.innerHTML = "";
    boxLayer.innerHTML = "";
    hitLayer.innerHTML = "";

    // Faint column shading from the drafted verticals.
    if (draft.v.length === 4 && draft.h.length >= 2) {
      draft.h.slice(0, -1).forEach(function (top, row) {
        draft.v.slice(0, -1).forEach(function (left, col) {
          if (col === 1) return;
          gridLayer.appendChild(el("rect", {
            x: left, y: top,
            width: draft.v[col + 1] - left,
            height: draft.h[row + 1] - top,
            fill: col === 0 ? "#f7efe3" : "#eef4ef",
            "fill-opacity": "0.55",
            "pointer-events": "none",
          }));
        });
      });
    }

    draft.h.forEach(function (y, index) {
      gridLayer.appendChild(makeLine("h", y, index));
    });
    draft.v.forEach(function (x, index) {
      gridLayer.appendChild(makeLine("v", x, index));
    });

    state.boxes.forEach(function (box) {
      const color = STATUS_COLORS[box.status] || "#999";
      const selected = box.box_id === selectedId;
      const group = el("g", {
        "data-box-id": box.box_id,
        class: "box" + (selected ? " sel" : ""),
      });
      group.appendChild(el("rect", {
        x: box.x1, y: box.y1,
        width: Math.max(box.x2 - box.x1, 0.5),
        height: Math.max(box.y2 - box.y1, 0.5),
        rx: 1.5,
        fill: color,
        "fill-opacity": selected ? "0.34" : (box.status === "excluded" ? "0.10" : "0.18"),
        stroke: color,
        "stroke-width": selected ? 3 : 1.4,
        "stroke-dasharray": (box.status === "excluded" || box.status === "stale") ? "4 2" : "none",
        class: "box-rect",
      }));
      if (box.text) {
        const room = Math.max(box.y2 - box.y1, 1);
        const label = el("text", {
          x: box.x1 + 2,
          y: box.y1 + Math.max(room * 0.72, 4),
          class: "box-label",
        });
        label.setAttribute("font-size", Math.max(Math.min(room * 0.6, 22), 3));
        label.textContent = box.text.length > 24 ? box.text.slice(0, 24) + "…" : box.text;
        group.appendChild(label);
      }
      group.addEventListener("click", function (event) {
        event.stopPropagation();
        selectedId = box.box_id;
        render();
        renderInspector();
      });
      boxLayer.appendChild(group);
    });

    syncInputs();
    updateSummary();
  }

  function makeLine(orientation, value, index) {
    const isH = orientation === "h";
    const line = el("line", isH
      ? { x1: bounds.minX, y1: value, x2: bounds.maxX, y2: value, class: "grid-line h" }
      : { x1: value, y1: bounds.minY, x2: value, y2: bounds.maxY, class: "grid-line v" });
    const hit = el("line", {
      x1: line.getAttribute("x1"), y1: line.getAttribute("y1"),
      x2: line.getAttribute("x2"), y2: line.getAttribute("y2"),
      class: "grid-hit",
    });

    hit.addEventListener("pointerdown", function (event) {
      event.preventDefault();
      event.stopPropagation();
      const point = svgPoint(event);
      dragging = {
        orientation: orientation,
        index: index,
        start: isH ? point.y : point.x,
        original: isH ? draft.h.slice() : draft.v.slice(),
      };
      line.classList.add("dragging");
      hit.classList.add("dragging");
      try { svg.setPointerCapture(event.pointerId); } catch (e) { /* ignore */ }
    });

    hit.addEventListener("dblclick", function (event) {
      event.preventDefault();
      event.stopPropagation();
      if (isH) draft.h.splice(index, 1);
      else draft.v.splice(index, 1);
      render();
    });

    // The visible line goes under the boxes; the invisible hit target sits
    // in a top layer so lines remain draggable where they cross a box.
    const group = el("g", {});
    group.appendChild(line);
    hitLayer.appendChild(hit);
    return group;
  }

  function svgPoint(event) {
    const point = svg.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    return point.matrixTransform(svg.getScreenCTM().inverse());
  }

  window.addEventListener("pointermove", function (event) {
    if (!dragging) return;
    const point = svgPoint(event);
    const delta = (dragging.orientation === "h" ? point.y : point.x) - dragging.start;
    const value = num(dragging.original[dragging.index] + delta);
    const list = dragging.original.slice();
    list[dragging.index] = value;
    list.sort(function (a, b) { return a - b; });
    dragging.index = list.indexOf(value);
    if (dragging.orientation === "h") draft.h = list;
    else draft.v = list;
    render();
  });

  window.addEventListener("pointerup", function () {
    if (!dragging) return;
    dragging = null;
    render();
  });

  function syncInputs() {
    if (document.activeElement !== verticalInput) verticalInput.value = draft.v.join(", ");
    if (document.activeElement !== horizontalInput) horizontalInput.value = draft.h.join(", ");
  }

  // ------------------------------------------------------------- status area
  function updateSummary() {
    const pill = document.getElementById("status-pill");
    if (!state.grid_valid) {
      pill.className = "pill bad";
      pill.textContent = "格线无效";
    } else if (state.pending) {
      pill.className = "pill warn";
      pill.textContent = "待核 " + state.pending + " 个框";
    } else {
      pill.className = "pill good";
      pill.textContent = "全部归位，可下载";
    }

    document.getElementById("status-counts").textContent = "· " +
      state.boxes.length + " 个文字框 " +
      STATUS_ORDER.filter(function (key) { return state.status_counts[key]; })
        .map(function (key) { return STATUS_LABELS[key] + " " + state.status_counts[key]; })
        .join("　");

    const invalid = document.getElementById("invalid-message");
    invalid.hidden = state.grid_valid;
    if (!state.grid_valid) {
      invalid.textContent = state.invalid + "。当前保留原有布局与归位结果。";
    }

    const download = document.getElementById("download-link");
    if (state.can_export) {
      download.className = "button primary";
      download.setAttribute("href", "/jobs/" + jobId + "/export.csv");
      download.removeAttribute("aria-disabled");
      download.removeAttribute("title");
    } else {
      download.className = "button disabled";
      download.removeAttribute("href");
      download.setAttribute("aria-disabled", "true");
      download.setAttribute("title", "没有待核框后才可下载");
    }

    document.getElementById("pending-notice").hidden = !state.pending;
    document.getElementById("pending-count").textContent = state.pending;

    cellsSummary.textContent = state.grid_valid
      ? "有效标注 " + state.annotated_count + " 格" +
        (state.stale_annotation_count
          ? " · 待重标 " + state.stale_annotation_count + " 格" : "") +
        " · 可打包 " + state.packable_count + " 格"
      : "格线无效，暂不能标注";

    const packable = state.can_pack && state.packable_count > 0;
    if (packable) {
      packLink.className = "button primary";
      packLink.setAttribute("href", "/jobs/" + jobId + "/export-pack.zip");
      packLink.removeAttribute("aria-disabled");
      packLink.removeAttribute("title");
    } else {
      packLink.className = "button disabled";
      packLink.removeAttribute("href");
      packLink.setAttribute("aria-disabled", "true");
      packLink.setAttribute(
        "title", "至少有一个标注有效且不与待核框重叠的格子后才能下载");
    }

    const dirty = !draftMatchesState();
    applyButton.classList.toggle("primary", dirty);
    applyButton.textContent = dirty ? "应用格线 *" : "应用格线";
    const draftWarning = document.getElementById("cell-draft-warning");
    if (draftWarning) draftWarning.hidden = !dirty;
  }

  // ------------------------------------------------------------- inspector
  function selectedBox() {
    return state.boxes.find(function (box) { return box.box_id === selectedId; });
  }

  function renderInspector() {
    const box = selectedBox();
    if (!box) {
      inspector.innerHTML = '<p class="muted">点击一个文字框查看详情。</p>';
      return;
    }
    const color = STATUS_COLORS[box.status] || "#333";
    const parts = [
      "<h3>框 " + escapeHtml(box.box_ref || box.box_id) + "</h3>",
      '<dl class="kv">',
      "<dt>文字</dt><dd>" +
        (box.text ? escapeHtml(box.text) : '<span class="muted">（空）</span>') + "</dd>",
      "<dt>坐标</dt><dd>" +
        [box.x1, box.y1, box.x2, box.y2].map(function (value) { return num(value); })
          .join(", ") + "</dd>",
      "<dt>状态</dt><dd style=\"color:" + color + "\">" +
        escapeHtml(STATUS_LABELS[box.status] || box.status) + "</dd>",
    ];
    if (box.row !== null && box.row !== undefined) {
      parts.push("<dt>归位</dt><dd>第 " + (box.row + 1) + " 行 · " +
        escapeHtml(COLUMN_LABELS[box.column] || "") + "</dd>");
    }
    parts.push("</dl>");

    if (box.note) {
      parts.push('<p class="' + (box.status === "stale" ? "note stale" : "note") + '">' +
        escapeHtml(box.note) + "</p>");
    }

    const actionable = box.status === "pending" || box.status === "stale";
    if (actionable) {
      parts.push('<div class="ops">');
      if (box.candidates.length) {
        parts.push('<div class="op"><select id="target-cell">');
        box.candidates.forEach(function (candidate) {
          parts.push('<option value="' + escapeHtml(candidate.key) + '">第 ' +
            (candidate.row + 1) + " 行 · " +
            escapeHtml(COLUMN_LABELS[candidate.column] || "") +
            "（重叠 " + Math.round(candidate.ratio * 100) + "%）</option>");
        });
        parts.push("</select>");
        parts.push('<button type="button" class="primary" id="assign-cell">归入此格</button></div>');
        parts.push('<p class="muted" style="margin:0">只列出与该框有面积重叠的格子。</p>');
      } else {
        parts.push('<p class="muted" style="margin:0">没有任何格子与该框重叠，只能排除。</p>');
      }
      parts.push('<button type="button" class="danger" id="exclude-box">排除此框</button>');
      if (box.decision) {
        parts.push('<button type="button" id="clear-decision">撤销原人工决定</button>');
      }
      parts.push("</div>");
    } else if (box.decision) {
      parts.push('<div class="ops"><button type="button" id="clear-decision">撤销人工决定</button></div>');
    }

    inspector.innerHTML = parts.join("");

    const assign = document.getElementById("assign-cell");
    if (assign) {
      assign.addEventListener("click", function () {
        sendDecision({
          box_id: box.box_id,
          kind: "cell",
          target_cell: document.getElementById("target-cell").value,
        });
      });
    }
    const exclude = document.getElementById("exclude-box");
    if (exclude) {
      exclude.addEventListener("click", function () {
        sendDecision({ box_id: box.box_id, kind: "exclude" });
      });
    }
    const clear = document.getElementById("clear-decision");
    if (clear) {
      clear.addEventListener("click", function () {
        request("/api/jobs/" + jobId + "/decisions/" + box.box_id, { method: "DELETE" })
          .then(applyState).catch(fail);
      });
    }
  }

  function sendDecision(payload) {
    request("/api/jobs/" + jobId + "/decisions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }).then(applyState).catch(fail);
  }

  // --------------------------------------------------------------- cells
  // The cell panel is the OCR-review surface: pick a cell cut from the saved
  // lines, look at the crop, type the paper original.  Only the saved grid is
  // used here — a line draft on the canvas is applied first, otherwise the
  // crop would not correspond to any saved state.
  function findCell(row, col) {
    return (state.cells || []).find(function (cell) {
      return cell.row === row && cell.col === col;
    });
  }

  const ANNOTATION_LABELS = {
    none: "未标注",
    valid: "标注有效",
    stale: "裁切已变化，需重标",
  };

  function renderCells() {
    cellGrid.innerHTML = "";
    if (!state.grid_valid || !state.cells.length) {
      cellGrid.innerHTML = '<p class="muted">格线确认后显示格子。</p>';
      return;
    }
    if (!state.image) {
      cellGrid.innerHTML = '<p class="muted">上传原图后可以查看裁片并标注。</p>';
      return;
    }
    const rows = state.cells.reduce(function (max, cell) {
      return Math.max(max, cell.row + 1);
    }, 0);
    const cols = state.cells.reduce(function (max, cell) {
      return Math.max(max, cell.col + 1);
    }, 0);
    cellGrid.style.gridTemplateColumns = "repeat(" + cols + ", minmax(0, 1fr))";
    for (let row = 0; row < rows; row += 1) {
      for (let col = 0; col < cols; col += 1) {
        const cell = findCell(row, col);
        const button = document.createElement("button");
        // `cell.annotation_state` and `cell.text` are refreshed by every
        // applyState, so the panel never shows a stale crop status.
        button.type = "button";
        button.className = "cell-tile";
        button.dataset.row = String(row);
        button.dataset.col = String(col);
        button.dataset.cropKey = cell ? cell.crop_key : "";
        if (!cell) {
          button.disabled = true;
          cellGrid.appendChild(button);
          continue;
        }
        if (cell.annotation_state) button.classList.add(cell.annotation_state);
        if (!cell.annotatable) button.classList.add("blocked");
        if (selectedCell && selectedCell.row === row && selectedCell.col === col) {
          button.classList.add("sel");
        }
        const label = document.createElement("span");
        label.className = "cell-tile-label";
        label.textContent = "第 " + (row + 1) + " 行 · " + (cell.column_label || "");
        button.appendChild(label);
        const state_ = document.createElement("span");
        state_.className = "cell-tile-state";
        state_.textContent = cell.annotatable
          ? (ANNOTATION_LABELS[cell.annotation_state] || cell.annotation_state)
          : "不可标注";
        button.appendChild(state_);
        if (cell.text) {
          const preview = document.createElement("span");
          preview.className = "cell-tile-text";
          preview.textContent = cell.text;
          button.appendChild(preview);
        }
        button.addEventListener("click", function () {
          if (draftMatchesState()) {
            selectCell(row, col);
            return;
          }
          // The crop must come from the saved lines; applying the draft first
          // keeps preview and annotation on one and the same state.
          window.alert("画布上有未应用的格线改动。请先“应用格线”，再查看格子裁片。");
        });
        cellGrid.appendChild(button);
      }
    }
  }

  function selectCell(row, col) {
    const cell = findCell(row, col);
    if (!cell) return;
    selectedCell = { row: row, col: col };
    renderCells();
    openCell(cell);
  }

  function openCell(cell) {
    cellModal = null;
    cellEditor.innerHTML = '<p class="muted">正在读取裁片…</p>';
    request("/api/jobs/" + jobId + "/cells/" + cell.row + "/" + cell.col)
      .then(function (data) {
        cellModal = data;
        renderCellEditor();
      })
      .catch(function (error) {
        cellEditor.innerHTML = '<p class="error">' + escapeHtml(error.message) +
          "</p>";
      });
  }

  function renderCellEditor() {
    const data = cellModal;
    if (!data) {
      cellEditor.innerHTML = '<p class="muted">点选一个格子查看裁片。</p>';
      return;
    }
    const parts = [
      "<h3>第 " + (data.row + 1) + " 行 · " +
        escapeHtml(data.column_label || data.column) + "</h3>",
      '<dl class="kv">',
      "<dt>裁切范围</dt><dd>" + escapeHtml(data.crop_key) + "</dd>",
      '<dt>像素校验</dt><dd class="mono">' +
        escapeHtml((data.crop_sha || "").slice(0, 16) || "—") + "</dd>",
      "<dt>状态</dt><dd>" + escapeHtml(
        ANNOTATION_LABELS[data.annotation_state] || data.annotation_state) + "</dd>",
      "</dl>",
    ];
    if (!data.annotatable) {
      parts.push('<p class="notice bad">' + escapeHtml(
        data.issue || "该格子无法裁图，不能标注") + "</p>");
      cellEditor.innerHTML = parts.join("");
      return;
    }
    parts.push('<div class="crop-preview"><img alt="裁片" src="/api/jobs/' +
      jobId + "/cells/" + data.row + "/" + data.col + "/crop.png?v=" +
      encodeURIComponent(data.crop_sha) + '"></div>');
    if (data.annotation_state === "stale") {
      parts.push('<p class="notice warn">裁切范围或像素与标注时不一致，' +
        "请重新查看裁片后录入纸面原文。</p>");
    }
    parts.push('<label class="annotation-field">纸面原文' +
      '<textarea id="cell-text" rows="4" maxlength="5000"></textarea></label>');
    parts.push('<div class="cell-actions">');
    parts.push('<button type="button" class="primary" id="save-annotation">保存原文</button>');
    if (data.annotation_state !== "none") {
      parts.push('<button type="button" class="danger" id="clear-annotation">' +
        "清除标注</button>");
    }
    parts.push("</div>");
    parts.push('<p class="muted annotation-note">保存时会核对裁切范围与像素；' +
      "任一变化都会拒绝保存并提示重新查看。</p>");
    cellEditor.innerHTML = parts.join("");

    const cropImage = cellEditor.querySelector(".crop-preview img");
    if (cropImage) {
      // A crop that fails to load must not look like an empty page; say so
      // and keep saving disabled for it.
      cropImage.addEventListener("error", function () {
        const box = cellEditor.querySelector(".crop-preview");
        box.classList.add("failed");
        box.textContent = "裁片加载失败，请刷新后重新查看该格子";
        const save = document.getElementById("save-annotation");
        if (save) save.disabled = true;
      });
    }

    const textarea = document.getElementById("cell-text");
    // For a stale annotation the old text is pre-filled so a re-entry can
    // start from it, but it is not reused until saved against this crop.
    textarea.value = data.text || data.previous_text || "";
    document.getElementById("save-annotation").addEventListener("click", function () {
      saveAnnotation(textarea.value);
    });
    const clear = document.getElementById("clear-annotation");
    if (clear) {
      clear.addEventListener("click", function () {
        request("/api/jobs/" + jobId + "/cells/" + data.row + "/" +
                data.col + "/annotation", { method: "DELETE" })
          .then(applyState)
          .catch(fail);
      });
    }
  }

  function saveAnnotation(text) {
    const data = cellModal;
    if (!data) return;
    request("/api/jobs/" + jobId + "/cells/" + data.row + "/" +
            data.col + "/annotation", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        crop_key: data.crop_key,
        crop_sha: data.crop_sha,
        text: text,
      }),
    }).then(applyState).catch(function (error) {
      window.alert(error.message);
      // The crop changed under the editor; reload the cell so the human is
      // looking at the current cut-out before retrying.
      openCell(findCell(data.row, data.col) || data);
    });
  }

  // ------------------------------------------------------------- state sync
  function applyState(next) {
    const previousSha = state && state.image ? state.image.pixel_sha : "";
    state = next;
    draft = { h: next.horizontal.slice(), v: next.vertical.slice() };
    if (!next.image || next.image.pixel_sha !== previousSha) pageImageUrl = "";
    if (selectedId && !selectedBox()) selectedId = null;
    if (selectedCell && !findCell(selectedCell.row, selectedCell.col)) {
      selectedCell = null;
      cellModal = null;
    }
    render();
    renderInspector();
    renderCells();
    updatePreview();
    if (selectedCell) {
      const cell = findCell(selectedCell.row, selectedCell.col);
      if (cell) openCell(cell);
    }
  }

  function updatePreview() {
    const tbody = document.querySelector("#preview-table tbody");
    tbody.innerHTML = "";
    state.rows.forEach(function (row) {
      const tr = document.createElement("tr");
      [row.row, row.name, row.spec, row.price].forEach(function (value, index) {
        const td = document.createElement("td");
        if (index === 0) td.className = "muted";
        td.textContent = value;
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    document.getElementById("preview-empty").hidden = state.rows.length > 0;
  }

  // ----------------------------------------------------------- line editing
  function applyLines() {
    lineError.hidden = true;
    const attempted = { h: draft.h.slice(), v: draft.v.slice() };
    request("/api/jobs/" + jobId + "/lines", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ horizontal: attempted.h, vertical: attempted.v }),
    }).then(function (data) {
      applyState(data);
      lineError.hidden = true;
    }).catch(function (error) {
      // The server refused the lines, so nothing was saved: put the canvas
      // and inputs back to the still-saved layout (the rejected draft is
      // kept in the message so the user can see what was wrong).
      draft = { h: state.horizontal.slice(), v: state.vertical.slice() };
      lineError.hidden = false;
      lineError.textContent = error.message + "（已保留原布局和归位结果）";
      render();
    });
  }

  applyButton.addEventListener("click", applyLines);

  document.getElementById("suggest-lines").addEventListener("click", function () {
    request("/api/jobs/" + jobId + "/suggest-lines", { method: "POST" })
      .then(function (data) {
        draft = { h: data.horizontal, v: data.vertical };
        render();
      })
      .catch(fail);
  });

  document.getElementById("reset-lines").addEventListener("click", function () {
    draft = { h: state.horizontal.slice(), v: state.vertical.slice() };
    lineError.hidden = true;
    render();
  });

  document.getElementById("add-horizontal").addEventListener("click", function () {
    addLine("h");
  });
  document.getElementById("add-vertical").addEventListener("click", function () {
    addLine("v");
  });

  function addLine(orientation) {
    const isH = orientation === "h";
    const list = isH ? draft.h : draft.v;
    const low = isH ? bounds.minY : bounds.minX;
    const high = isH ? bounds.maxY : bounds.maxX;
    const edges = [low].concat(list.filter(function (value) {
      return value > low && value < high;
    }), [high]);
    let best = { gap: -1, mid: (low + high) / 2 };
    for (let i = 0; i < edges.length - 1; i += 1) {
      const gap = edges[i + 1] - edges[i];
      if (gap > best.gap) best = { gap: gap, mid: (edges[i] + edges[i + 1]) / 2 };
    }
    const next = list.concat([num(best.mid)]).sort(function (a, b) { return a - b; });
    if (isH) draft.h = next;
    else draft.v = next;
    render();
  }

  // Inputs are the source of truth for typed coordinates, so parse on blur
  // and on apply; keep the canvas in sync as the user types.
  [verticalInput, horizontalInput].forEach(function (input) {
    input.addEventListener("input", function () {
      if (input === verticalInput) draft.v = parseList(input.value);
      else draft.h = parseList(input.value);
      render();
      // render() rewrites the other input; keep the focused one untouched.
      if (input === verticalInput) verticalInput.value = input.value;
      else horizontalInput.value = input.value;
    });
  });

  svg.addEventListener("click", function () {
    if (selectedId !== null) {
      selectedId = null;
      render();
      renderInspector();
    }
  });

  // ------------------------------------------------------------ bootstrap
  const initial = document.getElementById("initial-state");
  try {
    state = JSON.parse(initial.textContent);
  } catch (e) {
    state = null;
  }
  if (state) {
    applyState(state);
  } else {
    request("/api/jobs/" + jobId).then(applyState).catch(fail);
  }
})();
