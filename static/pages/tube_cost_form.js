const form = document.querySelector('body[data-page="tubes.cost_edit"] [data-tube-cost-form]');
if (form) {
  const syncOptions = () => {
    for (const option of form.querySelectorAll("[data-tube-price-option]")) {
      const active = option.querySelector('input[type="radio"]').checked;
      for (const field of option.querySelectorAll('input[inputmode="decimal"]')) {
        field.disabled = !active;
        field.required = active;
      }
    }
  };
  form.addEventListener("change", syncOptions);
  syncOptions();
}
