// User action only. Keep the existing password field and form submission.
(() => {
  const button = document.querySelector('[data-auth-mode="client"] .ns-login-eye');
  const field = document.getElementById('client-login-password');
  if (!button || !field || field.type !== 'password') return;
  const show = visible => {
    field.type = visible ? 'text' : 'password';
    button.setAttribute('aria-pressed', String(visible));
  };
  button.addEventListener('click', () => show(field.type === 'password'));
  const conceal = () => show(false);
  field.form.addEventListener('submit', conceal);
  window.addEventListener('pagehide', conceal);
  document.addEventListener('visibilitychange', () => { if (document.hidden) conceal(); });
  button.hidden = false;
})();
