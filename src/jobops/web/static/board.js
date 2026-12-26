/* The tracker. On the board, a card moves with the mouse. A drop presses the card's own button for
   that stage, so the server's rules decide, and touch, keyboard and pages without JavaScript
   use the same buttons. */
(() => {
  let card = null; // the one being dragged
  let moved = null; // the id of the card whose button was used: the answer replaces the board

  const columns = () => document.querySelectorAll("[data-stage]");
  const buttonFor = (column) => card?.querySelector(`button[data-to="${column?.dataset.stage}"]`);

  document.addEventListener("dragstart", (event) => {
    card = event.target.closest?.(".board-card") ?? null;
    if (!card) return;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", ""); // Firefox drags nothing without it
    const dragged = card;
    // Later, or the picture under the mouse would have these styles too
    setTimeout(() => {
      if (card !== dragged) return;
      card.classList.add("dragged");
      for (const column of columns()) column.classList.toggle("can-drop", Boolean(buttonFor(column)));
    });
  });

  document.addEventListener("dragover", (event) => {
    const column = event.target.closest?.("[data-stage]");
    const allowed = Boolean(buttonFor(column));
    for (const other of columns()) other.classList.toggle("over", allowed && other === column);
    if (allowed) event.preventDefault(); // this is what allows the drop
  });

  document.addEventListener("drop", (event) => {
    const button = buttonFor(event.target.closest?.("[data-stage]"));
    if (!button) return;
    event.preventDefault();
    button.click();
  });

  document.addEventListener("dragend", () => {
    card?.classList.remove("dragged");
    card = null;
    for (const column of columns()) column.classList.remove("can-drop", "over");
  });

  // The focus stays with the job, wherever its button moved it.
  document.addEventListener("click", (event) => {
    const job = event.target.closest('[id^="card-"]');
    if (job && event.target.closest("button")) moved = job.id;
  });
  document.addEventListener("htmx:afterSettle", () => {
    if (!moved) return;
    const link = document.getElementById(moved)?.querySelector("h3 a");
    moved = null;
    if (document.activeElement === document.body) link?.focus();
  });
})();
