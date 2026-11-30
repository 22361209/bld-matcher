export { inquiryAttachmentFilename } from "../components/excel_save.js?v=20261122-1";

export const clearQuoteCustomerValidity = (input) => {
  if (input && typeof input.setCustomValidity === "function") input.setCustomValidity("");
};

export function setupInquiryDownloadForm(form, { validate }) {
  const doc = form.ownerDocument;
  const win = doc.defaultView;
  const downloadButton = form.querySelector("[data-download-only-submit]");
  const writeButton = form.querySelector("[data-write-quotes-submit]");
  const customer = form.querySelector("input[name='customer_name']");
  const status = form.querySelector("[data-submit-wait-message]");
  const generatedLink = form.querySelector("[data-generated-excel-link]");
  const recovery = form.querySelector("[data-quote-recovery]");
  let busy = false;
  let writeLocked = false;

  const showStatus = (text, state) => {
    status.textContent = text;
    status.classList.remove("active", "error", "done");
    if (state) status.classList.add(state);
  };
  const showRecovery = (receipt) => {
    recovery.replaceChildren();
    if (receipt?.download_url && receipt.download_filename) {
      const attachment = doc.createElement("a");
      attachment.href = receipt.download_url;
      attachment.download = receipt.download_filename;
      attachment.textContent = "重新下载本次报价附件";
      recovery.append(attachment, "　");
    }
    const quotes = doc.createElement("a");
    quotes.href = receipt?.quotes_url || form.dataset.quotesUrl;
    quotes.textContent = "前往报价记录";
    recovery.append(quotes);
    recovery.hidden = false;
  };
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const writeQuotes = Boolean(writeButton && event.submitter === writeButton);
    if (busy || (writeQuotes && writeLocked) || !validate()) return;
    clearQuoteCustomerValidity(customer);
    if (writeQuotes && !customer.value.trim()) {
      const prompt = "写入报价前请填写客户名称。";
      showStatus(prompt, "error");
      customer.setCustomValidity(prompt);
      customer.reportValidity();
      clearQuoteCustomerValidity(customer);
      customer.focus();
      return;
    }
    if (!form.reportValidity()) return;

    busy = true;
    downloadButton.disabled = true;
    if (writeButton) writeButton.disabled = true;
    let awaitingWriteResponse = false;
    let receipt = null;
    try {
      const body = new win.FormData(form);
      generatedLink.hidden = true;
      showStatus(writeQuotes ? "正在生成 Excel 并写入报价记录…" : "正在生成 Excel…", "active");
      awaitingWriteResponse = writeQuotes;
      const response = await win.fetch(writeQuotes ? writeButton.formAction : form.action, {
        method: "POST", body, credentials: "same-origin",
        headers: { Accept: "application/json", "X-Requested-With": "fetch" },
      });
      if (response.redirected || !response.headers.get("Content-Type")?.includes("application/json")) {
        throw new Error("未收到导出结果，请检查登录状态后重试。");
      }
      const payload = await response.json();
      if (payload?.ok === false) {
        awaitingWriteResponse = false;
        throw new Error(payload.error || "生成 Excel 失败，请核对后重试。");
      }
      if (!response.ok || payload?.ok !== true) throw new Error("未收到导出结果。");
      if (writeQuotes) {
        receipt = payload;
        writeLocked = true;
        awaitingWriteResponse = false;
      }
      if (!payload.download_url || !payload.download_filename) throw new Error("未取得 Excel 附件链接。");
      generatedLink.href = payload.download_url;
      generatedLink.download = payload.download_filename;
      generatedLink.hidden = writeQuotes;
      generatedLink.click();
      showStatus(writeQuotes ? "报价已写入，已向浏览器发起附件下载。" : "已向浏览器发起 Excel 下载。", "done");
      if (receipt) showRecovery(receipt);
    } catch (error) {
      const message = error instanceof TypeError ? "附件读取失败，请检查网络连接。" : error.message;
      if (receipt) {
        showStatus(`报价已写入，未能发起附件下载。${message}`, "error");
        showRecovery(receipt);
      } else if (awaitingWriteResponse) {
        writeLocked = true;
        showStatus("未能确认报价是否已写入，请先到报价记录核对。", "error");
        showRecovery(null);
      } else {
        showStatus(message || "下载失败，请重试。", "error");
      }
    } finally {
      busy = false;
      downloadButton.disabled = false;
      if (writeButton) writeButton.disabled = writeLocked;
    }
  });
}

export const setupInquiryDownloads = (root, { validateAdjustments }) => {
  const doc = root.nodeType === 9 ? root : root.ownerDocument;
  const modal = root.querySelector("#download-excel-modal");

  const close = () => {
    if (!modal) return;
    modal.classList.remove("open");
    modal.setAttribute("aria-hidden", "true");
    doc.body.classList.remove("modal-open");
  };

  const validate = () => validateAdjustments({ beforeFocusInvalid: close });

  root.querySelectorAll("[data-price-mode]").forEach((select) => {
    const form = select.closest("form");
    const rateField = form?.querySelector("[data-exchange-rate-field]");
    const rateInput = form?.querySelector("[data-exchange-rate]");
    const syncRateField = () => {
      const needsRate = select.value === "usd";
      if (rateField instanceof HTMLElement) rateField.hidden = !needsRate;
      if (rateInput instanceof HTMLInputElement) {
        rateInput.disabled = !needsRate;
        rateInput.required = needsRate;
      }
    };
    select.addEventListener("change", syncRateField);
    syncRateField();
  });

  root.querySelectorAll("[data-open-download-modal]").forEach((button) => {
    button.addEventListener("click", () => {
      if (!modal) return;
      modal.classList.add("open");
      modal.setAttribute("aria-hidden", "false");
      doc.body.classList.add("modal-open");
      const select = modal.querySelector("[data-price-mode]");
      if (select instanceof HTMLElement) select.focus();
    });
  });
  root.querySelectorAll("[data-close-download-modal]").forEach((element) => {
    element.addEventListener("click", close);
  });

  const form = root.querySelector("[data-inquiry-download-form]");
  if (form) setupInquiryDownloadForm(form, { validate });

  doc.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && modal?.classList.contains("open") && !doc.querySelector("dialog[open]")) close();
  });
};
