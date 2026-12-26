(() => {
  const form = document.getElementById('sc-filters');
  const proposals = document.getElementById('sc-proposals');
  const status = document.getElementById('sc-status');
  const preview = document.getElementById('sc-results');
  const end = document.getElementById('sc-end');
  const start = document.getElementById('sc-start');
  const contracts = document.getElementById('sc-contracts');
  const key = () => JSON.stringify(Array.from(new FormData(form).entries()));
  const original = key();

  function check() {
    const chosen = Array.from(proposals.selectedOptions);
    const mixed = new Set(chosen.map(o => o.dataset.family)).size > 1;
    contracts.hidden = mixed || chosen.length < 2;
    for (const row of contracts.querySelectorAll('[data-proposal]')) {
      row.hidden = contracts.hidden || !chosen.some(o => o.value === row.dataset.proposal);
      row.querySelectorAll('input').forEach(input => { input.disabled = row.hidden; });
    }
    const invalid = start.value && end.value && end.value < start.value;
    status.classList.toggle('text-danger', Boolean(mixed || invalid));
    status.textContent = mixed ? 'Las propuestas seleccionadas no comparten un origen. Selecciona una propuesta y sus copias.'
      : invalid ? 'El mes final debe ser igual o posterior al inicial.'
      : chosen.length ? chosen.map(o => o.textContent.trim()).join('  ·  ')
      : 'Selecciona una propuesta o varias propuestas relacionadas.';
    form.querySelector('button[type="submit"]').disabled = mixed || Boolean(invalid) || !chosen.length;
    if (preview) {
      preview.hidden = original !== key();
      document.getElementById('sc-recheck').hidden = !preview.hidden;
    }
  }
  form.addEventListener('change', check);
  form.addEventListener('input', check);
  window.addEventListener('pageshow', check);
  check();
})();
