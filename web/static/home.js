// Use the launcher's current shop address. Selecting a page only edits the field.
const address = document.getElementById("start-url");
for (const button of document.querySelectorAll(".demo-targets [data-page]")) {
  button.addEventListener("click", () => {
    address.value = button.dataset.page;
    address.focus();
    address.select();
  });
  button.parentElement.hidden = false;
}
