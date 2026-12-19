/* "Why this score?" on the job list. The badge opens it on hover, keyboard focus or a tap;
   Escape, leaving it or a tap elsewhere closes it. The list is swapped by HTMX, so the
   listeners are on the document. */
(() => {
  let open = null; // the .score whose popover shows
  let dismissed = null; // closed with Escape while the mouse is still on it
  let pointer = ""; // what was last pressed: mouse, touch or pen

  const badge = (score) => score.querySelector(".badge");
  const scoreAt = (target) => (target instanceof Element ? target.closest(".job .score") : null);

  const hide = () => {
    if (open) badge(open).setAttribute("aria-expanded", "false");
    open = null;
  };

  const show = (score) => {
    if (score === open) return;
    hide();
    open = score;
    const popover = score.querySelector(".popover");
    popover.classList.remove("above");
    badge(score).setAttribute("aria-expanded", "true");
    const { bottom, height } = popover.getBoundingClientRect();
    const room = score.getBoundingClientRect().top;
    popover.classList.toggle("above", bottom > innerHeight && room > height + 8);
  };

  document.addEventListener("pointerover", (event) => {
    if (event.pointerType !== "mouse") return;
    const score = scoreAt(event.target);
    if (score !== dismissed) dismissed = null;
    if (score) {
      if (!dismissed) show(score);
    } else if (open && !badge(open).matches(":focus-visible")) {
      hide();
    }
  });

  document.addEventListener("focusin", (event) => {
    if (event.target.matches(".badge:focus-visible")) show(scoreAt(event.target));
  });

  document.addEventListener("focusout", (event) => {
    if (open && event.target === badge(open)) hide();
  });

  document.addEventListener("pointerdown", (event) => {
    pointer = event.pointerType;
  });

  document.addEventListener("click", (event) => {
    const score = scoreAt(event.target);
    if (!score) {
      hide();
    } else if (event.target.closest(".badge")) {
      const byMouse = event.detail > 0 && pointer === "mouse"; // hovering has opened it
      if (score === open && !byMouse) hide();
      else show(score);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !open) return;
    dismissed = open.matches(":hover") ? open : null;
    hide();
  });
})();
