document.querySelectorAll('[data-check-group]').forEach(group => {
  const dropdown = group.querySelector('details');
  if (!dropdown) return;
  const toggle = dropdown.querySelector('summary');
  const value = dropdown.querySelector('[data-check-value]');
  const all = dropdown.querySelector('[data-check-all]');
  const choices = [...dropdown.querySelectorAll('input[type="checkbox"][name]')];
  const done = dropdown.querySelector('.faro-done');
  const title = group.querySelector('legend').textContent.toLowerCase();
  const sync = () => {
    const selected = choices.filter(choice => choice.checked);
    const count = selected.length;
    choices[0].setCustomValidity(count ? '' : 'Selecciona al menos una opción.');
    if (all) {
      all.checked = count === choices.length;
      all.indeterminate = count > 0 && !all.checked;
    }
    const labels = selected.map(choice => choice.nextElementSibling.textContent);
    value.textContent = !count ? 'Selecciona ' + title : count === 1 ? labels[0] :
      all?.checked ? all.nextElementSibling.textContent : count + ' ' + title;
    toggle.title = all?.checked ? value.textContent : labels.join(', ');
  };
  if (all) {
    all.closest('label').hidden = false;
    all.addEventListener('change', () => {
      choices.forEach(choice => { choice.checked = all.checked; });
    });
  }
  const finish = () => {
    dropdown.open = false;
    toggle.focus();
  };
  const closeOutside = event => {
    if (dropdown.open && !dropdown.contains(event.target)) dropdown.open = false;
  };
  done.hidden = false;
  done.addEventListener('click', finish);
  dropdown.addEventListener('keydown', event => {
    if (event.key === 'Escape' && dropdown.open) {
      event.preventDefault();
      finish();
    }
  });
  // On narrow screens the panel pushes the next control down. Let a tap land before collapsing it.
  document.addEventListener('click', closeOutside);
  document.addEventListener('focusin', event => {
    if (!event.target.matches(':active')) closeOutside(event);
  });
  dropdown.addEventListener('change', sync);
  choices[0].addEventListener('invalid', () => {
    if (group.form.querySelector('input:invalid') === choices[0]) dropdown.open = true;
  });
  group.form.addEventListener('submit', () => { dropdown.open = false; });
  window.addEventListener('pageshow', () => {
    dropdown.open = false;
    sync();
  });
  sync();
});
