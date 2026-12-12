// Let the shared confirmation dialog handle destructive actions at document level first.
if (typeof window !== "undefined") {
  window.addEventListener("submit", async (event) => {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement)) return;
    const product = form.hasAttribute("data-versioned-product");
    const submitter = event.submitter;
    const alternateAction = submitter?.hasAttribute("formaction");
    if (product ? alternateAction : !form.querySelector("[data-versioned-edit]")) return;
    event.preventDefault();
    if (form.dataset.saving) return;
    form.dataset.saving = "true";
    form.setAttribute("aria-busy", "true");
    form.querySelector("[data-version-feedback]")?.remove();
    const action = alternateAction ? submitter.formAction : form.action;
    let message = "未能确认保存结果，请先核对最新资料。";
    try {
      const body = new FormData(form);
      const response = await fetch(action, {
        method: "POST",
        headers: { Accept: "application/json", "X-Requested-With": "fetch" },
        body,
        mode: "same-origin",
      });
      const result = await response.json();
      if (response.ok && result.ok) {
        if (product && body.get("embedded") === "1" && window.parent !== window) {
          window.parent.postMessage({ type: "bld:product-mutated", ok: true, message: result.message }, window.location.origin);
          return;
        }
        if (product && result.redirect_url) {
          const url = new URL(result.redirect_url, window.location.href);
          if (url.origin === window.location.origin) {
            window.location.assign(url.href);
            return;
          }
        }
        window.location.reload();
        return;
      }
      message = result.error || message;
    } catch {
      // Keep the visible draft even if the response is lost after a successful write.
    } finally {
      delete form.dataset.saving;
      form.removeAttribute("aria-busy");
    }
    const feedback = document.createElement("div");
    feedback.dataset.versionFeedback = "";
    feedback.className = "message error";
    feedback.setAttribute("role", "alert");
    feedback.textContent = message + " 当前输入已保留。";
    const latest = document.createElement("a");
    const url = new URL(window.location.href);
    if (product) url.searchParams.delete("embedded");
    latest.href = url.href;
    latest.target = "_blank";
    latest.rel = "noopener";
    latest.textContent = "在新窗口核对";
    feedback.append(latest);
    form.append(feedback);
    feedback.scrollIntoView({ block: "nearest" });
  });
  window.addEventListener("reset", (event) => event.target.querySelector("[data-version-feedback]")?.remove());
}
