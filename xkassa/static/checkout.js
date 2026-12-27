for (const button of document.querySelectorAll("[data-card]")) {
  button.addEventListener("click", () => {
    const digits = button.dataset.card;
    document.getElementById("card-number").value = digits.match(/.{4}/g).join(" ");
    document.getElementById("expiry").value = "12/39";
    document.getElementById("cvc").value = "000";
    for (const card of document.querySelectorAll("[data-card]")) {
      card.setAttribute("aria-pressed", String(card === button));
    }
  });
}
