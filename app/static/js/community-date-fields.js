// Browsers localize the segments of native date fields to the device. Keep that
// control for its picker, validation and ISO submission; type into a fixed DMY field.
(() => {
  function displayDate(iso) {
    if (!iso) return '';
    const [year, month, day] = iso.split('-');
    return `${day}/${month}/${year}`;
  }

  function isoDate(value) {
    // Eight digits also work on mobile number pads that have no slash key.
    const normalized = value.trim().replace(/\s+/g, '/');
    const parts = normalized.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/) ||
                  normalized.match(/^(\d{2})(\d{2})(\d{4})$/);
    if (!parts) return '';
    const [, day, month, year] = parts;
    return `${year}-${month.padStart(2, '0')}-${day.padStart(2, '0')}`;
  }

  for (const date of document.querySelectorAll('main input[type="date"]')) {
    const editor = document.createElement('input');
    editor.type = 'text';
    editor.className = date.className;
    editor.inputMode = 'numeric';
    editor.placeholder = 'DD/MM/AAAA';
    editor.title = 'Día/mes/año (DD/MM/AAAA)';
    editor.id = date.id + '-dmy';
    const labels = [...date.labels];
    const fieldName = labels.map(label => label.textContent.trim()).join(' ');
    for (const label of labels) label.htmlFor = editor.id;
    if (date.hasAttribute('aria-describedby')) editor.setAttribute('aria-describedby', date.getAttribute('aria-describedby'));
    if (date.hasAttribute('aria-label')) editor.setAttribute('aria-label', date.getAttribute('aria-label'));
    date.setAttribute('aria-label', 'Abrir calendario' + (fieldName ? ' · ' + fieldName : ''));

    const wrapper = document.createElement('span');
    wrapper.className = 'cp-date-field';
    const picker = document.createElement('span');
    picker.className = 'cp-date-field__picker';
    const icon = document.createElement('i');
    icon.className = 'bi bi-calendar3';
    icon.setAttribute('aria-hidden', 'true');
    date.before(wrapper);
    wrapper.append(editor, picker);
    picker.append(icon, date);

    function validate() {
      let message = '';
      if (editor.value && !date.value) message = 'Escriba una fecha válida en formato DD/MM/AAAA.';
      else if (date.validity.rangeUnderflow) message = 'La fecha debe ser igual o posterior a ' + displayDate(date.min) + '.';
      else if (date.validity.rangeOverflow) message = 'La fecha debe ser igual o anterior a ' + displayDate(date.max) + '.';
      editor.setCustomValidity(message);
    }

    function syncConstraints() {
      editor.disabled = date.disabled;
      editor.readOnly = date.readOnly;
      editor.required = date.required;
      picker.hidden = date.disabled || date.readOnly;
      validate();
    }

    let typing = false;
    function syncFromPicker() {
      if (!typing) editor.value = displayDate(date.value);
      validate();
    }
    function syncFromEditor(event) {
      // The native date setter rejects impossible dates (including non-leap February 29).
      date.value = isoDate(editor.value);
      if (event.type === 'change' && date.value) editor.value = displayDate(date.value);
      validate();
      typing = true;
      date.dispatchEvent(new Event(event.type, {bubbles: true}));
      typing = false;
    }
    editor.addEventListener('input', syncFromEditor);
    editor.addEventListener('change', syncFromEditor);
    date.addEventListener('input', syncFromPicker);
    date.addEventListener('change', syncFromPicker);
    date.form?.addEventListener('reset', () => queueMicrotask(syncFromPicker));
    new MutationObserver(syncConstraints).observe(date, {
      attributes: true, attributeFilter: ['disabled', 'readonly', 'required', 'min', 'max']
    });
    syncFromPicker();
    syncConstraints();
  }
})();
