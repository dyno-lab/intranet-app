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

  function bindAudit() {
    const button = document.getElementById('sc-audit-run');
    if (!button) return;
    const output = document.getElementById('sc-audit-output');
    if (output) {
      const search = document.getElementById('sc-audit-search');
      const filter = document.getElementById('sc-audit-filter');
      const normalize = value => value.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
      const rows = Array.from(output.querySelectorAll('[data-audit-state]'), row => ({
        row, state: row.dataset.auditState, label: normalize(row.cells[0].textContent)
      }));
      function apply() {
        const term = normalize(search.value.trim());
        let visible = 0;
        for (const {row, state, label} of rows) {
          const selected = !filter.value || (filter.value === 'review' ? state !== 'ok' : state === filter.value);
          row.hidden = !selected || !label.includes(term);
          if (!row.hidden) visible++;
        }
        document.getElementById('sc-audit-count').textContent = visible + ' de ' + rows.length + ' verificaciones';
        document.getElementById('sc-audit-empty').hidden = visible > 0;
        output.querySelector('.sc-audit-table').scrollTop = 0;
      }
      if (rows.some(item => item.state !== 'ok')) filter.value = 'review';
      search.addEventListener('input', apply);
      filter.addEventListener('change', apply);
      apply();
    }
  }

  // Refresh the server-calculated preview as a unit. Never re-create the
  // separate PDF form, which can already contain text and signed attachments.
  form.addEventListener('submit', async event => {
    const button = event.submitter;
    if (!button || button.id !== 'sc-audit-run') return;
    event.preventDefault();
    if (original !== key() || button.disabled) return;
    const message = document.getElementById('sc-audit-message');
    const output = document.getElementById('sc-audit-output');
    if (output) output.hidden = true;
    message.hidden = false;
    message.classList.remove('text-danger');
    message.textContent = 'Actualizando el resumen y comprobando los registros…';
    button.disabled = true;
    const url = new URL(form.action);
    url.search = new URLSearchParams(new FormData(form));
    url.searchParams.set('audit', '1');
    try {
      const response = await fetch(url, { cache: 'no-store', redirect: 'error' });
      if (!response.ok) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const summary = doc.getElementById('sc-summary');
      if (!summary?.querySelector('#sc-audit-output')) throw new Error();
      document.getElementById('sc-summary').replaceWith(summary);
      bindAudit();
      if (original === key()) document.getElementById('sc-audit').focus();
    } catch {
      message.classList.add('text-danger');
      message.textContent = 'No se pudo completar la auditoría. Verifica la sesión y vuelve a intentarlo. Se conservaron los complementos del PDF.';
    } finally {
      button.disabled = false;
    }
  });
  bindAudit();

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
