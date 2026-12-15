// Only an explicit click or keyboard activation of the confirmation button
// can release a hold. An ordinary save, including save-on-leave, stays pending.
export function createMigrationReview(form) {
  const panel = form.querySelector("[data-migration-review]");
  const confirm = panel.querySelector("[data-costing-approve]");
  let shown = null;
  const invalidate = () => {
    shown = null;
    confirm.disabled = true;
  };
  invalidate();
  const credit = form.elements.namedItem("scrap_credit_override");
  const focusCredit = () => {
    credit.scrollIntoView({block: "center"});
    credit.focus({preventScroll: true});
    credit.select();
  };
  panel.querySelector("[data-costing-review-credit]")?.addEventListener("click", focusCredit);
  panel.querySelector("[data-costing-defer]").addEventListener("click", () => {
    panel.open = false;
    panel.querySelector("summary").focus();
  });
  return {
    invalidate,
    displayed(snapshot) {
      shown = snapshot;
      confirm.disabled = false;
    },
    submission(submitter, snapshot) {
      if (!confirm || submitter !== confirm) return null;
      if (panel.querySelector("[data-costing-review-credit]") && credit.value === "") {
        focusCredit();
        throw new Error("请填写实际抵减额，确认无抵减时填 0。");
      }
      if (shown === null || shown !== snapshot) {
        throw new Error("请等取重和复算完成，核对新金额后再确认。");
      }
      return {confirmed: true};
    },
  };
}
