export const inquiryImageGallery = (value) => {
  if (Array.isArray(value)) return value;
  try {
    const parsed = JSON.parse(String(value || "[]"));
    return Array.isArray(parsed) ? parsed : [];
  } catch (_error) {
    return [];
  }
};

export const renderInquiryProductImage = (row, galleryValue) => {
  const cell = row.querySelector("[data-inquiry-image-cell]");
  if (!(cell instanceof HTMLElement)) return;
  const gallery = inquiryImageGallery(galleryValue);
  cell.replaceChildren();
  const first = gallery[0];
  if (!(first?.url || first?.thumb)) {
    const empty = document.createElement("span");
    empty.className = "inquiry-image-empty";
    empty.dataset.inquiryImageEmpty = "";
    empty.textContent = "无图";
    cell.append(empty);
    return;
  }
  const currentBld = row.dataset.currentBld || row.dataset.defaultBld || "";
  const link = document.createElement("button");
  link.className = "inquiry-image-link";
  link.type = "button";
  link.dataset.full = first.url || "";
  link.dataset.thumb = first.preview_thumb ?? first.thumb ?? "";
  link.title = `预览 ${currentBld} 产品图片`;
  link.dataset.inquiryProductImage = "";
  const image = document.createElement("img");
  image.className = "inquiry-product-thumb";
  image.src = first.thumb || first.url;
  image.alt = `${currentBld} 产品图片`;
  image.loading = "lazy";
  image.decoding = "async";
  link.append(image);
  cell.append(link);
};

if (typeof document !== "undefined") {
  const modal = document.querySelector("[data-inquiry-image-modal]");
  const preview = modal?.querySelector("[data-inquiry-preview-image]");
  const caption = modal?.querySelector("[data-inquiry-image-caption]");
  const closeButton = modal?.querySelector("button[data-close-inquiry-image]");
  let trigger = null;
  let thumb = "";
  let title = "";

  const close = () => {
    if (!trigger) return;
    modal.classList.remove("open");
    modal.setAttribute("aria-hidden", "true");
    document.body.classList.remove("modal-open");
    preview.removeAttribute("src");
    trigger.focus();
    trigger = null;
  };

  preview?.addEventListener("error", () => {
    if (!trigger) return;
    if (thumb && preview.getAttribute("src") !== thumb) {
      preview.src = thumb;
      caption.textContent = `${title}（缩略图）`;
      return;
    }
    preview.hidden = true;
    caption.textContent = `${title}暂无法显示`;
  });
  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (target?.closest("[data-close-inquiry-image]")) {
      close();
      return;
    }
    const button = target?.closest("[data-inquiry-product-image]");
    if (!button || !modal || !preview || !caption || !closeButton) return;
    const full = button.dataset.full;
    thumb = button.dataset.thumb || "";
    if (!full && !thumb) return;
    trigger = button;
    title = button.querySelector("img")?.alt || "产品图片";
    preview.hidden = false;
    preview.alt = title;
    preview.src = full || thumb;
    caption.textContent = full ? title : `${title}（缩略图）`;
    modal.classList.add("open");
    modal.setAttribute("aria-hidden", "false");
    document.body.classList.add("modal-open");
    closeButton.focus();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") close();
  });
}
