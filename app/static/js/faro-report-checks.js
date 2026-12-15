document.querySelectorAll('[data-check-group]').forEach(group => {
  const all = group.querySelector('[data-check-all]');
  const choices = [...group.querySelectorAll('input[type="checkbox"][name]')];
  if (!choices.length) return;
  const sync = () => {
    const count = choices.filter(choice => choice.checked).length;
    choices[0].setCustomValidity(count ? '' : 'Selecciona al menos una opción.');
    if (all) {
      all.checked = count === choices.length;
      all.indeterminate = count > 0 && !all.checked;
    }
  };
  if (all) {
    all.closest('label').hidden = false;
    all.addEventListener('change', () => {
      choices.forEach(choice => { choice.checked = all.checked; });
    });
  }
  group.addEventListener('change', sync);
  sync();
});
