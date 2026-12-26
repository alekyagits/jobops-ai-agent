/* The skill search above the list: a combobox (WAI-ARIA list autocomplete). The chosen
   skills live in the filter form's hidden "skills" and "match", so every other filter
   keeps them. The server draws the chips; after each answer the form follows them. */
(() => {
  const input = document.getElementById("skill-search");
  const panel = document.getElementById("skill-panel");
  const list = document.getElementById("skill-options");
  const message = document.getElementById("skill-message");
  const form = document.getElementById("filters");
  // Without this script the bar is sent with the form. It goes first: while two fields are
  // named "skills", form.elements.skills is both of them.
  input.removeAttribute("name");
  const { skills, match } = form.elements;

  let shownFor = null; // the text the options on screen are for
  let active = -1;
  let timer = 0;
  let request = null;
  let chipByKey = false; // a chip was removed from the keyboard: the focus needs a new place

  const chosen = () => skills.value.split(",").filter(Boolean);
  const options = () => [...list.children];

  const close = () => {
    clearTimeout(timer);
    request?.abort();
    shownFor = null;
    active = -1;
    panel.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  };

  const activate = (index) => {
    active = index;
    options().forEach((option, i) => option.setAttribute("aria-selected", String(i === index)));
    const option = list.children[index];
    if (!option) return input.removeAttribute("aria-activedescendant");
    input.setAttribute("aria-activedescendant", option.id);
    option.scrollIntoView({ block: "nearest" });
  };

  const part = (className, text) => {
    const span = document.createElement("span");
    span.className = className;
    span.textContent = text;
    return span;
  };

  const show = (text, found) => {
    const have = chosen();
    const rows = found.filter((s) => !have.includes(s.skill));
    list.replaceChildren(
      ...rows.map((s, i) => {
        const option = document.createElement("li");
        option.id = `skill-option-${i}`;
        option.setAttribute("role", "option");
        option.dataset.skill = s.skill;
        option.append(
          part("name", s.skill),
          part("jobs", ` \u00B7 ${s.jobs} ${s.jobs === 1 ? "job" : "jobs"} `),
          part("category", s.category),
        );
        return option;
      }),
    );
    shownFor = text;
    list.hidden = rows.length === 0;
    message.textContent = rows.length
      ? ""
      : found.length
        ? "Already in your search"
        : `No tool or service matches "${text}"`;
    panel.hidden = false;
    input.setAttribute("aria-expanded", String(rows.length > 0));
    activate(rows.length ? 0 : -1);
  };

  const load = async () => {
    clearTimeout(timer);
    request?.abort();
    const text = input.value.trim();
    if (!text) return close();
    const mine = (request = new AbortController());
    const query = new URLSearchParams({ profile: form.elements.profile.value, q: text });
    if (form.elements.region) query.set("region", form.elements.region.value);
    try {
      const response = await fetch(`/skills/suggest?${query}`, { signal: mine.signal });
      if (!response.ok) throw new Error(String(response.status));
      const found = await response.json();
      if (mine === request && !mine.signal.aborted) show(text, found);
    } catch {
      if (!mine.signal.aborted) close();
    }
  };

  const search = (names) => {
    skills.value = names.join(",");
    htmx.trigger(form, "change");
  };

  const pick = (option) => {
    if (!option) return;
    const name = option.dataset.skill;
    input.value = "";
    close();
    search([...chosen(), name]);
  };

  input.addEventListener("input", () => {
    clearTimeout(timer);
    if (input.value.trim()) timer = setTimeout(load, 150);
    else close();
  });

  input.addEventListener("keydown", async (event) => {
    if (event.isComposing) return;
    const last = options().length - 1;
    const open = !panel.hidden && last >= 0;
    switch (event.key) {
      case "ArrowDown":
      case "ArrowUp":
        event.preventDefault();
        if (!open) return void load();
        if (event.key === "ArrowDown") activate(active >= last ? 0 : active + 1);
        else activate(active <= 0 ? last : active - 1);
        return;
      case "Enter":
        event.preventDefault(); // it belongs to the filter form
        if (shownFor !== input.value.trim()) await load(); // typed faster than the answer came
        if (shownFor !== null) pick(list.children[active]);
        return;
      case "Escape":
        if (!panel.hidden) event.preventDefault();
        close();
        return;
      case "Backspace":
        if (!input.value && !event.repeat && chosen().length) search(chosen().slice(0, -1));
    }
  });

  input.addEventListener("blur", close);
  panel.addEventListener("pointerdown", (event) => event.preventDefault()); // keeps the focus
  list.addEventListener("click", (event) => pick(event.target.closest("[role=option]")));

  document.addEventListener("click", (event) => {
    const link = event.target.closest("#picked a, .no-skills a");
    if (link) chipByKey = event.detail === 0 && !link.id;
  });

  document.addEventListener("htmx:afterSettle", () => {
    const now = document.getElementById("picked");
    skills.value = now?.dataset.skills ?? "";
    match.value = now?.dataset.match ?? "";
    if (chipByKey) input.focus();
    chipByKey = false;
  });
})();
