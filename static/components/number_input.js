// Let the wheel scroll the table/page, never step a focused numeric field.
document.addEventListener("wheel", (event) => {
  const field = event.target;
  if (!event.ctrlKey && field instanceof HTMLInputElement && field.type === "number" && field === document.activeElement) {
    field.blur();
  }
}, { capture: true, passive: true });
