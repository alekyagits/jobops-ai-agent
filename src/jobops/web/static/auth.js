/* The pages before sign-in work without this. It adds a button that shows a password, and
   keeps a double click from sending a form, or going to Google, twice. */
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
})();
