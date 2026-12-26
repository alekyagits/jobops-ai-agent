/* The short message after a button in the list. It leaves by itself, but not while the mouse
   or the focus is on it: the Undo in it must be reachable. */
(() => {
  const toast = document.getElementById("toast");
  const STAYS = 8000;
  let timer = 0;

  const clear = () => {
    clearTimeout(timer);
    toast.replaceChildren();
  };
  const start = () => {
    clearTimeout(timer);
    timer = setTimeout(() => (toast.matches(":hover, :focus-within") ? start() : clear()), STAYS);
  };

  document.addEventListener("htmx:oobAfterSwap", (event) => {
    if (event.detail.target === toast) start();
  });

  // Another list: the job of the message may not be in it.
  document.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target?.id === "results") clear();
  });

  // Undo leaves with its message, so the focus goes to the job it brought back.
  let back = null;
  toast.addEventListener("click", (event) => {
    back = event.target.closest("[data-job]")?.dataset.job ?? null;
  });
  document.addEventListener("htmx:afterSettle", () => {
    if (!back) return;
    const row = document.getElementById(back);
    back = null;
    if (document.activeElement === document.body) row?.querySelector("h2 a")?.focus();
  });
})();
