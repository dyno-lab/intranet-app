// An empty owner identifies an existing shared fiscal year.
for (const periods of document.querySelectorAll('select[data-period-choices]')) {
  const program = periods.form.querySelector('select[name="program_id"]');
  const refresh = () => {
    for (const option of periods.options) {
      const excluded = Boolean(program.value && option.dataset.owner && option.dataset.owner !== program.value);
      option.disabled = excluded;
      option.hidden = excluded;
    }
    if (periods.selectedOptions[0]?.disabled) periods.value = '';
  };
  program.addEventListener('change', refresh);
  refresh();
}
