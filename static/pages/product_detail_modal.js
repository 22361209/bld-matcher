export const resolveProductDetailTemplate = (trigger, root) => {
  const cardTemplate = trigger
    ?.closest?.("[data-product-mobile-card]")
    ?.querySelector?.("[data-product-detail-template]");
  if (cardTemplate) return cardTemplate;

  const productId = trigger?.dataset?.productDetailId;
  if (!productId || !root?.querySelectorAll) return null;
  for (const template of root.querySelectorAll("[data-product-detail-template]")) {
    if (template.dataset?.productId === productId || template.getAttribute?.("data-product-detail-template") === productId) {
      return template;
    }
  }
  return null;
};

export const copyTextToClipboard = async (
  text,
  {
    navigatorRef = typeof navigator !== "undefined" ? navigator : null,
    documentRef = typeof document !== "undefined" ? document : null,
    fallbackContainer = null,
  } = {},
) => {
  const value = String(text || "").trim();
  if (!value) return false;

  if (typeof navigatorRef?.clipboard?.writeText === "function") {
    try {
      await navigatorRef.clipboard.writeText(value);
      return true;
    } catch {
      // Fall back to execCommand when clipboard permissions or HTTP origin block async clipboard.
    }
  }

  if (!documentRef?.createElement || typeof documentRef.execCommand !== "function") return false;
  const host = fallbackContainer || documentRef.body;
  if (!host?.appendChild) return false;

  const textarea = documentRef.createElement("textarea");
  textarea.value = value;
  textarea.setAttribute("readonly", "");
  textarea.setAttribute("aria-hidden", "true");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  textarea.style.pointerEvents = "none";
  host.appendChild(textarea);
  try {
    textarea.focus?.({ preventScroll: true });
    textarea.select?.();
    textarea.setSelectionRange?.(0, value.length);
    return Boolean(documentRef.execCommand("copy"));
  } catch {
    return false;
  } finally {
    textarea.remove?.();
  }
};

export const setupProductDetailModal = ({
  dialog,
  bldHeading,
  body,
  content,
  footer,
  toast,
  closeTriggers = [],
  copyText = copyTextToClipboard,
  documentRef = typeof document !== "undefined" ? document : null,
  windowRef = typeof window !== "undefined" ? window : null,
} = {}) => {
  const setTimer = windowRef?.setTimeout?.bind(windowRef) || setTimeout;
  const clearTimer = windowRef?.clearTimeout?.bind(windowRef) || clearTimeout;
  let toastTimer = null;
  let copiedChip = null;
  let copiedChipTimer = null;

  const clearToast = () => {
    if (toastTimer !== null) {
      clearTimer(toastTimer);
      toastTimer = null;
    }
    if (toast) {
      toast.hidden = true;
      toast.textContent = "";
    }
  };

  const clearCopiedChip = () => {
    if (copiedChipTimer !== null) {
      clearTimer(copiedChipTimer);
      copiedChipTimer = null;
    }
    copiedChip?.classList?.remove("is-copied");
    copiedChip = null;
  };

  const showToast = (message) => {
    if (!toast) return;
    clearToast();
    toast.textContent = message;
    toast.hidden = false;
    toastTimer = setTimer(() => {
      toast.hidden = true;
      toast.textContent = "";
      toastTimer = null;
    }, 1800);
  };

  const setMode = (mode = "view") => {
    const normalized = mode === "edit" ? "edit" : "view";
    if (dialog?.dataset) dialog.dataset.detailMode = normalized;
    if (footer) footer.hidden = normalized !== "edit";
    return normalized;
  };

  const populate = (template) => {
    if (!dialog || !content || !template?.content) return false;
    clearToast();
    clearCopiedChip();
    const bldNo = String(template.dataset?.productBldNo || "").trim();
    const productId = String(template.dataset?.productId || "").trim();
    if (bldHeading) bldHeading.textContent = bldNo || "产品详细信息";
    if (dialog.dataset) dialog.dataset.productId = productId;
    setMode("view");
    content.replaceChildren(template.content.cloneNode(true));
    if (body) body.scrollTop = 0;
    documentRef?.body?.classList?.add("modal-open");
    return true;
  };

  const close = () => {
    if (!dialog?.open) return;
    dialog.close();
  };

  const handleClosed = () => {
    clearToast();
    clearCopiedChip();
    setMode("view");
    if (dialog?.dataset) dialog.dataset.productId = "";
    if (bldHeading) bldHeading.textContent = "产品详细信息";
    content?.replaceChildren?.();
    documentRef?.body?.classList?.remove("modal-open");
  };

  const handleCopyChip = async (chip) => {
    const code = String(chip?.dataset?.copyCode || "").trim();
    if (!code) return false;
    const copied = await copyText(code, { fallbackContainer: dialog });
    if (copied) {
      clearCopiedChip();
      copiedChip = chip;
      chip.classList?.add("is-copied");
      copiedChipTimer = setTimer(() => {
        chip.classList?.remove("is-copied");
        if (copiedChip === chip) copiedChip = null;
        copiedChipTimer = null;
      }, 1400);
      showToast(`已复制 ${code}`);
    } else {
      showToast("复制失败，请手动选择");
    }
    return copied;
  };

  closeTriggers.forEach((trigger) => {
    trigger?.addEventListener("click", close);
  });

  dialog?.addEventListener("click", (event) => {
    if (event.target === dialog) {
      close();
      return;
    }
    const copyChip = event.target?.closest?.("[data-copy-code]");
    if (!copyChip) return;
    event.preventDefault();
    void handleCopyChip(copyChip);
  });

  return {
    populate,
    close,
    handleClosed,
    setMode,
    handleCopyChip,
  };
};
