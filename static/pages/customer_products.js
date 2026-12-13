/* 客户详情页「客户产品编码」页签：新增/编辑弹窗、图纸预览与上传弹窗。 */

const JSON_HEADERS = { Accept: "application/json", "X-Requested-With": "fetch" };

const csrfToken = () => document.querySelector("input[name='csrf_token']")?.value || "";

export const isCustomerDrawingFileName = (name) => /\.(pdf|png|jpe?g|webp)$/.test(String(name || "").toLowerCase());

export const customerDrawingDropError = (files) => {
  const count = Number(files?.length || 0);
  if (count > 1) return "每次只能拖入一份图纸，请重新选择。";
  const file = files?.[0];
  if (!file || !isCustomerDrawingFileName(file.name)) return "仅支持 PDF、PNG、JPG、WEBP 图纸。";
  return "";
};

export const assignCustomerDrawingFile = (
  input,
  file,
  droppedFiles = null,
  DataTransferConstructor = globalThis.DataTransfer,
) => {
  if (!input || !file) return false;
  if (droppedFiles && droppedFiles.length !== 1) {
    try {
      input.value = "";
    } catch (_error) {
      // The drop handler also clears real file inputs; keep this helper safe for non-DOM callers.
    }
    return false;
  }
  if (droppedFiles) {
    try {
      input.files = droppedFiles;
      if (input.files?.[0] === file) return true;
    } catch (_error) {
      // Some engines only accept a FileList created by their own DataTransfer implementation.
    }
  }
  if (typeof DataTransferConstructor !== "function") return false;
  try {
    const transfer = new DataTransferConstructor();
    transfer.items.add(file);
    input.files = transfer.files;
    return input.files?.[0] === file;
  } catch (_error) {
    return false;
  }
};

if (typeof document !== "undefined" && document.body?.dataset.page === "customers.detail") {
  const resetModalPosition = (modal) => {
    const panel = modal?.querySelector("[data-draggable-modal-panel]");
    if (!panel) return;
    panel.style.transform = "";
    panel.dataset.dragX = "0";
    panel.dataset.dragY = "0";
  };
  const openModal = (modal) => {
    if (!modal) return;
    resetModalPosition(modal);
    modal.classList.add("open");
    modal.setAttribute("aria-hidden", "false");
    document.body.classList.add("modal-open");
  };
  const closeModal = (modal) => {
    if (!modal) return;
    modal.classList.remove("open");
    modal.setAttribute("aria-hidden", "true");
    document.body.classList.remove("modal-open");
    resetModalPosition(modal);
  };

  document.querySelectorAll("[data-draggable-modal-panel]").forEach((panel) => {
    const handle = panel.querySelector("[data-modal-drag-handle]");
    if (!handle) return;
    panel.dataset.dragX = "0";
    panel.dataset.dragY = "0";
    handle.addEventListener("mousedown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      const startX = event.clientX;
      const startY = event.clientY;
      const originX = Number(panel.dataset.dragX || 0);
      const originY = Number(panel.dataset.dragY || 0);
      const onMove = (moveEvent) => {
        const nextX = originX + moveEvent.clientX - startX;
        const nextY = originY + moveEvent.clientY - startY;
        panel.dataset.dragX = String(nextX);
        panel.dataset.dragY = String(nextY);
        panel.style.transform = `translate(${nextX}px, ${nextY}px)`;
      };
      const onUp = () => {
        document.removeEventListener("mousemove", onMove);
        document.removeEventListener("mouseup", onUp);
      };
      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", onUp);
    });
  });

  // 新增商品弹窗：BLD 号候选联动客户产品编码。
  const productModal = document.querySelector("[data-customer-product-modal]");
  const productForm = document.querySelector("[data-customer-product-form]");
  const bldInput = productForm?.querySelector("[data-customer-product-bld]");
  const codeInput = productForm?.querySelector("[data-customer-product-code]");
  const createDrawingIntake = productForm?.querySelector("[data-customer-product-create-drawing-intake]");
  const createDrawingBrowse = productForm?.querySelector("[data-customer-product-create-drawing-browse]");
  const createDrawingInput = productForm?.querySelector("[data-customer-product-create-drawing-input]");
  const createDrawingTitle = productForm?.querySelector("[data-customer-product-create-drawing-title]");
  const createDrawingNote = productForm?.querySelector("[data-customer-product-create-drawing-note]");
  const createDrawingStatus = productForm?.querySelector("[data-customer-product-create-drawing-status]");
  let createDrawingDragDepth = 0;

  const resetCreateDrawingSelection = () => {
    createDrawingDragDepth = 0;
    createDrawingIntake?.classList.remove("drag-over", "has-media");
    if (createDrawingTitle instanceof HTMLElement) createDrawingTitle.textContent = "拖入客户图纸或点击选择";
    if (createDrawingNote instanceof HTMLElement) {
      createDrawingNote.textContent = "支持 PDF / PNG / JPG / WEBP，单个文件不超过 20 MB";
    }
    if (createDrawingStatus instanceof HTMLElement) {
      createDrawingStatus.textContent = "";
      createDrawingStatus.classList.remove("error");
    }
  };

  const showCreateDrawingSelection = (file) => {
    if (!(file instanceof File) || !isCustomerDrawingFileName(file.name)) {
      if (createDrawingInput instanceof HTMLInputElement) createDrawingInput.value = "";
      resetCreateDrawingSelection();
      if (createDrawingStatus instanceof HTMLElement) {
        createDrawingStatus.textContent = "仅支持 PDF、PNG、JPG、WEBP 客户图纸。";
        createDrawingStatus.classList.add("error");
      }
      return false;
    }
    createDrawingIntake?.classList.add("has-media");
    if (createDrawingTitle instanceof HTMLElement) createDrawingTitle.textContent = file.name;
    if (createDrawingNote instanceof HTMLElement) createDrawingNote.textContent = "保存商品时将一并上传为客户图纸 V1";
    if (createDrawingStatus instanceof HTMLElement) {
      createDrawingStatus.textContent = `已选择 ${file.name}`;
      createDrawingStatus.classList.remove("error");
    }
    return true;
  };

  if (createDrawingIntake instanceof HTMLElement && createDrawingInput instanceof HTMLInputElement) {
    createDrawingBrowse?.addEventListener("click", () => createDrawingInput.click());
    createDrawingInput.addEventListener("change", () => {
      const file = createDrawingInput.files?.[0];
      if (file) showCreateDrawingSelection(file);
      else resetCreateDrawingSelection();
    });
    createDrawingIntake.addEventListener("dragenter", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      createDrawingDragDepth += 1;
      createDrawingIntake.classList.add("drag-over");
    });
    createDrawingIntake.addEventListener("dragover", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    });
    createDrawingIntake.addEventListener("dragleave", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      createDrawingDragDepth -= 1;
      if (createDrawingDragDepth > 0) return;
      createDrawingIntake.classList.remove("drag-over");
    });
    createDrawingIntake.addEventListener("drop", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      createDrawingDragDepth = 0;
      createDrawingIntake.classList.remove("drag-over");
      const droppedFiles = event.dataTransfer.files;
      const dropError = customerDrawingDropError(droppedFiles);
      if (dropError) {
        createDrawingInput.value = "";
        resetCreateDrawingSelection();
        if (createDrawingStatus instanceof HTMLElement) {
          createDrawingStatus.textContent = dropError;
          createDrawingStatus.classList.add("error");
        }
        return;
      }
      const file = droppedFiles[0];
      if (!assignCustomerDrawingFile(createDrawingInput, file, droppedFiles)) {
        createDrawingInput.value = "";
        resetCreateDrawingSelection();
        if (createDrawingStatus instanceof HTMLElement) {
          createDrawingStatus.textContent = "当前浏览器无法接收拖入文件，请点击选择图纸。";
          createDrawingStatus.classList.add("error");
        }
        return;
      }
      showCreateDrawingSelection(file);
    });
  }

  document.querySelector("[data-open-customer-product-modal]")?.addEventListener("click", () => {
    productForm?.reset();
    resetCreateDrawingSelection();
    openModal(productModal);
    bldInput?.focus();
  });
  document.querySelectorAll("[data-close-customer-product-modal]").forEach((element) => {
    element.addEventListener("click", () => closeModal(productModal));
  });
  bldInput?.addEventListener("input", () => {
    const value = bldInput.value.trim().toUpperCase();
    if (!value || !(codeInput instanceof HTMLInputElement)) return;
    const option = Array.from(document.querySelectorAll("#customer-product-bld-options option"))
      .find((candidate) => candidate.value.toUpperCase() === value);
    if (option) codeInput.value = option.dataset.code || "";
  });

  // 编辑商品弹窗：普通表单 POST，动作地址与字段来自行按钮。
  const editModal = document.querySelector("[data-customer-product-edit-modal]");
  const editForm = document.querySelector("[data-customer-product-edit-form]");
  document.querySelectorAll("[data-close-customer-product-edit-modal]").forEach((element) => {
    element.addEventListener("click", () => closeModal(editModal));
  });

  // 图纸预览/上传弹窗。
  const drawingModal = document.querySelector("[data-customer-drawing-modal]");
  const stage = drawingModal?.querySelector("[data-drawing-stage]");
  const caption = drawingModal?.querySelector("[data-drawing-caption]");
  const prevButton = drawingModal?.querySelector("[data-drawing-prev]");
  const nextButton = drawingModal?.querySelector("[data-drawing-next]");
  const downloadLink = drawingModal?.querySelector("[data-drawing-download]");
  const setCurrentButton = drawingModal?.querySelector("[data-drawing-set-current]");
  const importButton = drawingModal?.querySelector("[data-drawing-import-catalog]");
  const intake = drawingModal?.querySelector("[data-drawing-intake]");
  const browseButton = drawingModal?.querySelector("[data-drawing-browse]");
  const fileInput = drawingModal?.querySelector("[data-drawing-file-input]");
  const revisionInput = drawingModal?.querySelector("[data-drawing-revision-input]");
  const uploadStatus = drawingModal?.querySelector("[data-drawing-upload-status]");
  let drawingState = null;
  let dragDepth = 0;

  const setUploadStatus = (message = "", isError = false) => {
    if (!(uploadStatus instanceof HTMLElement)) return;
    uploadStatus.textContent = message;
    uploadStatus.classList.toggle("error", isError);
  };

  const versionText = (version) => {
    const parts = [`V${version.version_no}`];
    if (version.revision_label) parts.push(version.revision_label);
    const date = String(version.created_at || "").slice(0, 10);
    if (date) parts.push(date);
    return parts.join(" · ");
  };

  const renderDrawing = () => {
    if (!drawingState || !(stage instanceof HTMLElement)) return;
    const version = drawingState.versions[drawingState.index] || null;
    stage.innerHTML = "";
    if (!version) {
      const empty = document.createElement("p");
      empty.className = "drawing-modal-empty";
      empty.textContent = "暂无图纸，可在下方上传第一个版本。";
      stage.appendChild(empty);
    } else if (version.previewable && version.content_type === "application/pdf") {
      const frame = document.createElement("iframe");
      frame.className = "drawing-modal-frame";
      frame.src = version.preview_url;
      frame.title = `${drawingState.bldNo} ${drawingState.kindLabel} V${version.version_no}`;
      stage.appendChild(frame);
    } else if (version.previewable) {
      const image = document.createElement("img");
      image.src = version.preview_url;
      image.alt = `${drawingState.bldNo} ${drawingState.kindLabel} V${version.version_no}`;
      stage.appendChild(image);
    } else {
      const unsupported = document.createElement("p");
      unsupported.className = "drawing-modal-empty";
      unsupported.textContent = "该格式不支持在线预览，请下载查看。";
      stage.appendChild(unsupported);
    }
    if (caption instanceof HTMLElement) {
      caption.textContent = version
        ? `${drawingState.bldNo} · ${drawingState.kindLabel} — ${version.is_current ? "当前版本" : "历史版本"}：${versionText(version)}`
        : `${drawingState.bldNo} · ${drawingState.kindLabel} — 暂无版本`;
    }
    const multiple = drawingState.versions.length > 1;
    if (prevButton) prevButton.hidden = !multiple;
    if (nextButton) nextButton.hidden = !multiple;
    if (downloadLink instanceof HTMLAnchorElement) {
      downloadLink.hidden = !version;
      if (version) downloadLink.href = version.download_url;
    }
    if (setCurrentButton) setCurrentButton.hidden = !version || version.is_current;
    if (importButton) {
      importButton.hidden = drawingState.kind !== "bld" || !drawingState.importUrl;
      importButton.disabled = !drawingState.catalogHasDrawing;
      importButton.title = drawingState.catalogHasDrawing
        ? "将产品目录图纸引入为新的 BLD 图纸版本"
        : "产品目录暂无图纸";
    }
  };

  const updateOpenerBadge = () => {
    const opener = drawingState?.opener;
    if (!(opener instanceof HTMLElement)) return;
    const current = drawingState.versions.find((version) => version.is_current);
    let badge = opener.querySelector(".customer-drawing-badge");
    const label = opener.querySelector(".customer-drawing-open-label");
    if (current) {
      const text = `V${current.version_no}${current.revision_label ? ` · ${current.revision_label}` : ""}`;
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "customer-drawing-badge";
        opener.prepend(badge);
      }
      badge.textContent = text;
      if (label) label.textContent = "预览";
    } else {
      badge?.remove();
      if (label) label.textContent = "未上传";
    }
  };

  const clearDrawing = () => {
    if (stage) stage.innerHTML = "";
    if (caption) caption.textContent = "";
    for (const control of [prevButton, nextButton, setCurrentButton, importButton, downloadLink]) {
      if (control) control.hidden = true;
    }
    downloadLink?.removeAttribute("href");
    if (revisionInput) revisionInput.value = "";
    if (fileInput) fileInput.value = "";
    setUploadStatus();
    dragDepth = 0;
    intake?.classList.remove("drag-over");
  };

  const setDrawingBusy = busy => {
    for (const control of [prevButton, nextButton, setCurrentButton, browseButton, fileInput, revisionInput]) {
      if (control) control.disabled = busy;
    }
    if (importButton) importButton.disabled = busy || !drawingState?.catalogHasDrawing;
  };

  // A completed write affects the original row, even if a different dialog is now open.
  // Replace the entire row so its two badges, editable values and revision always agree.
  const refreshProductRow = (state, html) => {
    const template = document.createElement("template");
    template.innerHTML = html;
    const row = template.content.querySelector("[data-customer-product-row]");
    const opener = row?.querySelector(`[data-open-drawing-modal][data-kind="${state.kind}"]`);
    if (!opener || row.dataset.customerProductRow !== state.productId) {
      throw new Error("商品行已变化，请刷新页面核对。");
    }
    state.row.replaceWith(row);
    state.row = row;
    state.opener = opener;
  };

  const refreshDrawingVersions = async (state, keepVersionNo = 0) => {
    const afterWrite = keepVersionNo > 0;
    // Only the read used to open the dialog can be abandoned. A successful
    // write must still fetch the new revision for the product it changed.
    const response = await fetch(state.versionsUrl + (afterWrite ? "?row=1" : ""), {
      credentials: "same-origin",
      headers: JSON_HEADERS,
      signal: afterWrite ? undefined : state.controller.signal,
    });
    const payload = await response.json();
    if (!response.ok || !payload.ok) throw new Error(payload.error || "图纸版本读取失败，请稍后重试。");
    if (String(payload.product_id) !== state.productId || payload.kind !== state.kind) {
      throw new Error("商品或图纸位不符，请刷新页面核对。");
    }
    if (afterWrite && state.row?.isConnected) refreshProductRow(state, payload.row_html);
    if (drawingState !== state) return;
    state.bldNo = payload.bld_no;
    state.version = payload.version;
    state.catalogRevision = payload.catalog_revision;
    state.versions = payload.versions || [];
    state.catalogHasDrawing = Boolean(payload.catalog_has_drawing);
    const index = state.versions.findIndex(version => afterWrite ? version.version_no === keepVersionNo : version.is_current);
    state.index = Math.max(0, index);
    state.loaded = true;
    renderDrawing();
    updateOpenerBadge();
  };

  const openDrawingModal = async (button) => {
    const row = button.closest("[data-customer-product-row]");
    if (row?.inert) return;
    drawingState?.controller.abort();
    const state = {
      opener: button,
      row,
      productId: button.dataset.productId,
      kind: button.dataset.kind,
      kindLabel: button.dataset.kindLabel || "图纸",
      bldNo: button.dataset.bldNo || "",
      versionsUrl: button.dataset.versionsUrl,
      uploadUrl: button.dataset.uploadUrl,
      currentUrl: button.dataset.currentUrl,
      importUrl: button.dataset.importUrl || "",
      catalogHasDrawing: false,
      versions: [],
      index: 0,
      controller: new AbortController(),
      loaded: false,
      writing: false,
    };
    drawingState = state;
    clearDrawing();
    setDrawingBusy(true);
    if (caption) caption.textContent = "正在读取图纸版本…";
    openModal(drawingModal);
    try {
      await refreshDrawingVersions(state);
      if (drawingState === state) setDrawingBusy(false);
    } catch (error) {
      if (drawingState === state && caption) caption.textContent = error?.message || "图纸版本读取失败。";
    }
  };

  const closeDrawingModal = () => {
    drawingState?.controller.abort();
    drawingState = null;
    closeModal(drawingModal);
    clearDrawing();
  };

  document.querySelectorAll("[data-close-customer-drawing-modal]").forEach((element) => {
    element.addEventListener("click", closeDrawingModal);
  });

  prevButton?.addEventListener("click", () => {
    if (!drawingState?.versions.length) return;
    drawingState.index = (drawingState.index + drawingState.versions.length - 1) % drawingState.versions.length;
    renderDrawing();
  });
  nextButton?.addEventListener("click", () => {
    if (!drawingState?.versions.length) return;
    drawingState.index = (drawingState.index + 1) % drawingState.versions.length;
    renderDrawing();
  });

  const changeDrawing = async (state, url, body, progress, success) => {
    if (!url || !state.loaded || state.writing || state !== drawingState) return;
    state.writing = true;
    if (state.row) state.row.inert = true;
    setDrawingBusy(true);
    setUploadStatus(progress);
    let saved = false;
    try {
      const response = await fetch(url, {
        method: "POST", body, credentials: "same-origin",
        headers: { ...JSON_HEADERS, "X-CSRF-Token": csrfToken() },
      });
      const payload = await response.json();
      if (response.status === 409 && body.has("files")) {
        throw new Error(`${payload.error || "图纸已变化。"} 已保留所选文件 ${body.get("files").name}，请核对后重新打开上传。`);
      }
      if (!response.ok || !payload.ok) throw new Error(payload.error || "保存失败，请稍后重试。");
      saved = true;
      await refreshDrawingVersions(state, payload.version_no);
      if (state !== drawingState) return;
      if (revisionInput) revisionInput.value = "";
      if (fileInput) fileInput.value = "";
      const current = state.versions.find(version => version.is_current);
      setUploadStatus(current?.version_no === payload.version_no
        ? success(payload.version_no) : "图纸已变化，请核对当前版本。");
    } catch (error) {
      if (state !== drawingState) return;
      setUploadStatus(saved ? "图纸已保存，读取新资料失败，请刷新页面核对。" : error?.message || "结果不确定，请刷新核对。", true);
    } finally {
      state.writing = false;
      if (state.row) state.row.inert = false;
      if (state === drawingState) setDrawingBusy(false);
    }
  };

  setCurrentButton?.addEventListener("click", () => {
    const state = drawingState;
    const version = state?.versions[state.index];
    if (!version || version.is_current) return;
    const body = new FormData();
    body.append("version_no", String(version.version_no));
    body.append("file_id", String(version.file_id));
    body.append("version", state.version);
    return changeDrawing(state, state.currentUrl, body, "正在切换版本…", number => `已切换为 V${number} 作为当前版本。`);
  });

  importButton?.addEventListener("click", () => {
    const state = drawingState;
    if (!state?.catalogHasDrawing) return;
    const body = new FormData();
    body.append("version", state.version);
    body.append("catalog_revision", state.catalogRevision);
    return changeDrawing(state, state.importUrl, body, "正在引入产品目录图纸…",
      number => `产品目录图纸已引入为 V${number}，并设为当前版本。`);
  });

  const uploadDrawingFile = async (file) => {
    if (!drawingState?.uploadUrl) return;
    if (!(file instanceof File)) {
      setUploadStatus("未读取到图纸文件。", true);
      return;
    }
    if (!isCustomerDrawingFileName(file.name)) {
      setUploadStatus("仅支持 PDF、PNG、JPG、WEBP 图纸文件。", true);
      return;
    }
    const body = new FormData();
    body.append("version", drawingState.version);
    body.append("files", file);
    const revision = revisionInput instanceof HTMLInputElement ? revisionInput.value.trim() : "";
    if (revision) body.append("revision_label", revision);
    await changeDrawing(drawingState, drawingState.uploadUrl, body, `正在上传 ${file.name}…`,
      number => `已上传 V${number}，并设为当前版本。`);
  };

  if (intake instanceof HTMLElement && fileInput instanceof HTMLInputElement) {
    browseButton?.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => {
      const file = fileInput.files?.[0];
      if (file) uploadDrawingFile(file);
    });
    intake.addEventListener("dragenter", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      dragDepth += 1;
      intake.classList.add("drag-over");
    });
    intake.addEventListener("dragover", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    });
    intake.addEventListener("dragleave", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      dragDepth -= 1;
      if (dragDepth > 0) return;
      intake.classList.remove("drag-over");
    });
    intake.addEventListener("drop", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      dragDepth = 0;
      intake.classList.remove("drag-over");
      const droppedFiles = event.dataTransfer.files;
      const dropError = customerDrawingDropError(droppedFiles);
      if (dropError) {
        setUploadStatus(dropError, true);
        return;
      }
      if (!drawingState?.loaded || drawingState.writing) return;
      if (!assignCustomerDrawingFile(fileInput, droppedFiles[0], droppedFiles)) {
        setUploadStatus("拖入失败，请用选择文件按钮上传。", true);
        return;
      }
      uploadDrawingFile(droppedFiles[0]);
    });
  }

  document.addEventListener("click", (event) => {
    const editButton = event.target.closest("[data-open-customer-product-edit]");
    if (editButton && editForm instanceof HTMLFormElement) {
      editForm.action = editButton.dataset.updateUrl || "";
      editForm.querySelector('[name="version"]').value = editButton.dataset.version || "";
      editForm.querySelector("[data-version-feedback]")?.remove();
      const bldField = editForm.querySelector("[data-customer-product-edit-bld]");
      const codeField = editForm.querySelector("[data-customer-product-edit-code]");
      const nameField = editForm.querySelector("[data-customer-product-edit-name]");
      if (bldField instanceof HTMLInputElement) bldField.value = editButton.dataset.bldNo || "";
      if (codeField instanceof HTMLInputElement) codeField.value = editButton.dataset.code || "";
      if (nameField instanceof HTMLInputElement) nameField.value = editButton.dataset.name || "";
      openModal(editModal);
      codeField?.focus();
      return;
    }
    const drawingButton = event.target.closest("[data-open-drawing-modal]");
    if (drawingButton) openDrawingModal(drawingButton);
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (drawingModal?.classList.contains("open")) closeDrawingModal();
    if (editModal?.classList.contains("open")) closeModal(editModal);
    if (productModal?.classList.contains("open")) closeModal(productModal);
  });
}
