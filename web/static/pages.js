// pages.js — Petits comportements communs à toutes les pages (aucun script en ligne : CSP)
(function () {
  'use strict';
  // Bouton « Copier » : data-copy="id de l'élément input à copier"
  document.addEventListener('click', async (e) => {
    const button = e.target.closest('[data-copy]');
    if (!button) return;
    const input = document.getElementById(button.dataset.copy);
    if (!input) return;
    input.select();
    try {
      await navigator.clipboard.writeText(input.value);
    } catch (err) {
      document.execCommand('copy');
    }
    const label = button.textContent;
    button.textContent = 'Copié ✓';
    setTimeout(() => { button.textContent = label; }, 1500);
  });
  // Formulaires à confirmer : data-confirm="message"
  document.addEventListener('submit', (e) => {
    const message = e.target.dataset && e.target.dataset.confirm;
    if (message && !window.confirm(message)) e.preventDefault();
  });
})();
