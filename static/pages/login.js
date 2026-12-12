const clientMode = document.querySelector("[data-login-client-mode]");

const syncClientMode = () => {
  if (!(clientMode instanceof HTMLInputElement)) return;
  clientMode.value = window.matchMedia("(max-width: 760px)").matches ? "mobile" : "desktop";
};

syncClientMode();
clientMode?.form?.addEventListener("submit", syncClientMode);

const password = document.getElementById("login-password");
const reveal = document.querySelector(".login-reveal");
if (password instanceof HTMLInputElement && reveal instanceof HTMLButtonElement) {
  const setVisible = (visible) => {
    password.type = visible ? "text" : "password";
    reveal.setAttribute("aria-pressed", String(visible));
  };
  reveal.hidden = false;
  reveal.addEventListener("click", () => setVisible(password.type === "password"));
  password.form?.addEventListener("submit", () => setVisible(false));
  window.addEventListener("pagehide", () => setVisible(false));
}
