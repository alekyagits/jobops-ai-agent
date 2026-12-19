/* The dark mode button. Loaded before the page is drawn, so that a saved choice never
   flashes the other colours. Without a choice the pages follow the system setting. */
(() => {
  const KEY = "jobops-theme";
  const root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: dark)");

  const saved = () => {
    try {
      return localStorage.getItem(KEY);
    } catch {
      return null; // storage is blocked: follow the system
    }
  };

  const save = (theme) => {
    try {
      localStorage.setItem(KEY, theme);
    } catch {
      // the choice then lasts until the next page
    }
  };

  const show = (theme) => {
    root.dataset.theme = theme;
    document.querySelector(".theme")?.setAttribute("aria-pressed", String(theme === "dark"));
  };

  const current = () => {
    const theme = saved();
    return theme === "dark" || theme === "light" ? theme : system.matches ? "dark" : "light";
  };

  show(current());
  document.addEventListener("DOMContentLoaded", () => show(current()));
  system.addEventListener("change", () => show(current()));
  addEventListener("storage", () => show(current())); // changed in another tab
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".theme")) return;
    const theme = root.dataset.theme === "dark" ? "light" : "dark";
    save(theme);
    show(theme);
  });
})();
