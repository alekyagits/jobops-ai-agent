/* The pages before sign-in work without this. It adds a button that shows a password, keeps
   a double click from sending a form, or going to Google, twice, and moves the left panel. */
(() => {
  for (const input of document.querySelectorAll('.auth input[type="password"]')) {
    const name = input.labels[0]?.firstChild.textContent.trim() || "password";
    const button = document.createElement("button");
    button.type = "button";
    const show = (visible) => {
      input.type = visible ? "text" : "password";
      button.textContent = visible ? "Hide" : "Show";
      button.setAttribute("aria-label", `${button.textContent} ${name}`);
    };
    const box = document.createElement("span");
    box.className = "secret";
    input.replaceWith(box);
    box.append(input, button);
    show(false);
    button.addEventListener("click", () => show(input.type === "password"));
    // sent as a password, so that the browser does not keep it as ordinary text
    input.form?.addEventListener("submit", () => show(false));
  }

  const once = (event, element) => {
    if (element.getAttribute("aria-disabled") === "true") event.preventDefault();
    else element.setAttribute("aria-disabled", "true");
  };
  for (const form of document.querySelectorAll(".auth form")) {
    form.addEventListener("submit", (event) => {
      const button = form.querySelector('button:not([type="button"])');
      if (button) once(event, button);
    });
  }
  const google = document.querySelector(".auth .google");
  google?.addEventListener("click", (event) => {
    if (!(event.ctrlKey || event.metaKey || event.shiftKey)) once(event, google);
  });
  // Back shows the page as it was left: let it be used again
  addEventListener("pageshow", () => {
    for (const element of document.querySelectorAll('.auth [aria-disabled="true"]')) {
      element.removeAttribute("aria-disabled");
    }
  });

  // The panel moves, except while someone fills in the form or has pressed Pause.
  // "still" shows the finished picture; "hold" stops a round where it is.
  const KEY = "jobops-motion";
  const pitch = document.querySelector(".pitch");
  const motion = document.querySelector(".motion");
  let paused = false;
  try {
    paused = localStorage.getItem(KEY) === "off";
  } catch {
    // storage is blocked: the choice lasts until the next page
  }
  const move = (typing) => {
    const started = ["run", "hold"].includes(pitch.dataset.motion);
    pitch.dataset.motion = !paused && !typing ? "run" : started ? "hold" : "still";
    motion.textContent = paused ? "Play" : "Pause";
    motion.setAttribute("aria-label", `${motion.textContent} the animation`);
  };
  const inForm = () => document.activeElement?.closest("form") != null;
  motion.hidden = false;
  move(inForm() || document.querySelector(".auth [autofocus]") !== null);
  document.addEventListener("focusin", () => move(inForm()));
  // Later, so that the next field has the focus. In another window the field keeps it.
  document.addEventListener("focusout", () => setTimeout(() => move(inForm())));
  motion.addEventListener("click", () => {
    paused = !paused;
    try {
      localStorage.setItem(KEY, paused ? "off" : "on");
    } catch {
      // see above
    }
    move(inForm());
  });
})();
