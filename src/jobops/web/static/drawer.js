/* The job drawer beside the list. A click on a card opens it and adds ?job=ID to the
   address, so it can be linked and Back closes it. The dialog element does the rest:
   Escape, the overlay, and keeping the focus inside. */
(() => {
  const dialog = document.getElementById("drawer");
  let loading = 0; // the latest request; older answers are dropped
  let returnTo = null; // where the focus goes after closing
  let shown = false; // open, and the work after closing is still to do
  let steppingBack = null; // resolves when the step back after closing has landed
  let tappedPopover = false; // this tap only closes a score popover

  const jobIn = (href) => new URL(href).searchParams.get("job");
  const withJob = (href, id) => {
    const url = new URL(href);
    if (id) url.searchParams.set("job", id);
    else url.searchParams.delete("job");
    return url.href;
  };
  let list = withJob(location.href, null); // the list on the page, without a job

  const open = async (id, source) => {
    const mine = ++loading;
    const response = await fetch(source, { headers: { "HX-Request": "true" } }).catch(() => null);
    if (mine !== loading) return false;
    if (!response?.ok) {
      location.assign(`/jobs/${id}${new URL(list).search}`); // its own page says what is wrong
      return false;
    }
    dialog.innerHTML = await response.text();
    if (mine !== loading) return false;
    htmx.process(dialog);
    shown = true;
    if (!dialog.open) dialog.showModal();
    else dialog.querySelector(".close").focus(); // the focused element was just replaced
    return true;
  };

  const openCard = async (card, selector) => {
    const from = card.closest("li").id; // job-ID in the list, pick-ID above it
    const id = from.replace(/^\w+-/, "");
    await steppingBack?.promise; // or it would undo the step forward below
    if (!(await open(id, card.dataset.drawer))) return;
    returnTo = { id, from, selector };
    history.pushState({ drawer: id }, "", withJob(location.href, id));
  };

  document.addEventListener(
    "pointerdown",
    (event) => {
      tappedPopover =
        event.pointerType !== "mouse" && document.querySelector(".badge[aria-expanded=true]") !== null;
    },
    true,
  );

  document.addEventListener("click", (event) => {
    const card = event.target.closest(".job, .pick");
    if (!card) return;
    if (event.target.closest(".peek")) return void openCard(card, ".peek");
    if (event.target.closest("a, button, details, .popover") || tappedPopover) return;
    if (String(getSelection())) return; // selecting text is not a click
    openCard(card, ":is(h2, h3) a");
  });

  // The work after closing is done at once. The close event can come so late that another
  // job is already open, so it is only used when the browser closes the dialog by itself.
  const closed = (byHistory) => {
    if (!shown) return;
    shown = false;
    loading++;
    if (byHistory) {
      // Back or Forward: the address is already right
    } else if (history.state?.drawer) {
      steppingBack = Promise.withResolvers();
      history.back();
    } else history.replaceState(history.state, "", withJob(location.href, null));
    const id = returnTo?.id ?? dialog.querySelector("[data-job]")?.dataset.job;
    // a pick that was saved or skipped in the drawer is gone: then its row in the list
    const row = document.getElementById(returnTo?.from) ?? document.getElementById(`job-${id}`);
    (row?.querySelector(returnTo?.selector ?? ":is(h2, h3) a") ?? row?.querySelector("button"))?.focus();
    returnTo = null;
  };

  const close = (byHistory = false) => {
    dialog.close();
    closed(byHistory);
  };

  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    close();
  });
  dialog.addEventListener("submit", (event) => {
    if (event.target.method !== "dialog") return;
    event.preventDefault();
    close();
  });
  dialog.addEventListener("close", () => {
    if (!dialog.open) closed(false);
  });

  // Only a press that starts on the overlay closes: selecting text may end there.
  let pressed = null;
  dialog.addEventListener("pointerdown", (event) => (pressed = event.target));
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog && pressed === dialog) close();
  });

  // Registered before htmx's own handler. When only the drawer differs, the list stays.
  addEventListener("popstate", (event) => {
    steppingBack?.resolve();
    steppingBack = null;
    if (withJob(location.href, null) !== list) return;
    event.stopImmediatePropagation();
    const id = jobIn(location.href);
    if (id) {
      const url = new URL(list);
      open(id, `/jobs/${id}/drawer${url.search}`);
    } else if (dialog.open) {
      close(true);
    }
  });
  document.addEventListener("htmx:pushedIntoHistory", () => (list = withJob(location.href, null)));

  // A button in the drawer is replaced by the answer: keep the focus near it.
  document.addEventListener("htmx:afterSettle", () => {
    if (dialog.open && !dialog.contains(document.activeElement)) {
      dialog.querySelector("#drawer-actions :is(button, a)")?.focus();
    }
  });

  const noteSays = (event, text) => {
    const form = event.target.closest?.(".note");
    if (form) form.querySelector("#note-status").textContent = text;
  };
  document.addEventListener("input", (event) => noteSays(event, "Saving\u2026"));
  for (const failed of ["htmx:responseError", "htmx:sendError"]) {
    document.addEventListener(failed, (event) =>
      noteSays(event, "Not saved. Check that JobOps is running, then change the note again."),
    );
  }

  if (dialog.open) {
    dialog.removeAttribute("open"); // the server opened it; this makes it modal
    dialog.showModal();
    shown = true;
  }
})();
