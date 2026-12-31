(() => {
  'use strict';
  const root = document.getElementById('work-plan');
  const find = selector => root.querySelector(selector);
  const all = selector => root.querySelectorAll(selector);
  const month = find('.wp-month');
  document.addEventListener('click', e => {
    if (!month.contains(e.target)) month.open = false;
  });
  month.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      month.open = false;
      month.querySelector('summary').focus();
    }
  });
  if (!find('[data-view]')) return;

  const data = find('#wp-data') ? JSON.parse(find('#wp-data').textContent) : null;
  let day = Number(root.dataset.day);
  let tab = root.dataset.tab;
  let busy = false;
  let dirty = false;
  const forms = {};
  const error = find('.wp-error');
  const warn = () => !dirty || window.confirm('Hay cambios sin guardar. ¿Quieres descartarlos?');

  function showDay(d) {
    day = d;
    const selected = find('[data-date="' + d + '"]');
    all('[data-date]').forEach(btn => btn.setAttribute('aria-pressed', btn === selected));
    all('[data-agenda]').forEach(agenda => { agenda.hidden = Number(agenda.dataset.agenda) !== day; });
    find('[data-title-day]').textContent = selected.dataset.label;
    if (find('[data-switch]')) {
      const link = find('[data-switch]');
      const url = new URL(link.href);
      url.searchParams.set('day', d);
      link.href = url;
    }
    if (data) {
      find('[data-short-date]').textContent = selected.dataset.label.split(' ').slice(1).join(' ');
      syncRepeat();
    }
  }

  function showService(code) {
    let count = 0;
    all('[data-filter]').forEach(btn => btn.setAttribute('aria-pressed', btn.dataset.filter === code));
    all('[data-service]').forEach(row => {
      row.hidden = row.dataset.service !== code;
      if (!row.hidden) count++;
    });
    find('[data-no-topics]').hidden = count > 0;
  }

  function showTab(name) {
    tab = name;
    all('button[data-tab]').forEach(btn => btn.setAttribute('aria-pressed', btn.dataset.tab === tab));
    all('[data-view]').forEach(view => { view.hidden = view.dataset.view !== tab; });
  }

  function syncRepeat() {
    const form = forms.event;
    const dates = data.repeats[day];
    const label = form.querySelector('.wp-repeat');
    label.hidden = !dates.length || !!form.dataset.index || form.elements.kind.value === 'last';
    form.elements.repeat.checked = false;
    label.querySelector('span').textContent = dates.length === 1
      ? 'Repetir también el día ' + dates[0] : 'Repetir este mes los días ' + dates.join(', ');
  }

  function reset(form, item, index) {
    form.reset();
    error.hidden = true;
    dirty = false;
    if (form === forms.settings) return;
    const event = form === forms.event;
    const picker = form.querySelector('[data-choose]');
    const kind = event ? (item?.kind || 'activity') : 'activity';
    if (event) {
      form.elements.kind.value = kind;
      form.elements.day.value = item?.day || day;
      form.querySelector('.wp-move').hidden = !item;
      form.querySelector('[data-short-date]').hidden = !!item;
    }
    form.querySelector('[data-title]').textContent = event
      ? (item ? 'Editar actividad' : 'Nueva actividad') : (item ? 'Editar tema' : 'Nuevo tema');
    form.querySelector('[data-remove]').hidden = !item;
    if (item) form.dataset.index = index;
    else delete form.dataset.index;
    form.elements.name.value = item?.name || '';
    picker.value = catalogOption(picker, item)?.value || '';
    filterCatalog(form);
    syncFields(form);
    if (item?.code && !picker.value) {
      form.querySelector('[data-results]').textContent = 'Código anterior ' + item.code + ' · Selecciona la actividad del catálogo para guardar.';
    }
  }

  const searchable = text => text.normalize('NFD').replace(/[\u0300-\u036f]/g, '')
    .toLowerCase().replace(/[^a-z0-9]/g, '');

  function catalogOption(picker, item) {
    if (!item?.code) return null;
    const matches = Array.from(picker.querySelectorAll('option[data-activity-id]')).filter(opt =>
      item.activity_code_id ? opt.value === String(item.activity_code_id) : opt.dataset.planCode === item.code
    );
    return matches.length === 1 ? matches[0] : null;
  }

  function addTopicChoices(picker) {
    const group = document.createElement('optgroup');
    group.label = 'Temas del mes';
    data.topics.forEach((topic, index) => {
      const activity = catalogOption(picker, topic);
      if (!activity) return;
      const option = new Option(topic.code + ' · ' + topic.name, 'topic-' + index);
      option.dataset.topicId = activity.value;
      option.dataset.planCode = topic.code;
      option.dataset.name = topic.name;
      group.append(option);
    });
    if (group.childElementCount) picker.options[0].after(group);
  }

  function filterCatalog(form) {
    const query = searchable(form.querySelector('[data-search]').value);
    const picker = form.querySelector('[data-choose]');
    const matches = new Set();
    for (const group of picker.querySelectorAll('optgroup')) {
      let found = 0;
      for (const opt of group.children) {
        opt.hidden = !!query && !searchable(opt.textContent).includes(query) &&
          !searchable(opt.dataset.planCode).includes(query);
        if (!opt.hidden) {
          matches.add(opt.dataset.topicId || opt.value);
          found++;
        }
      }
      group.hidden = found === 0;
    }
    if (picker.selectedOptions[0]?.hidden) picker.value = '';
    const count = matches.size;
    form.querySelector('[data-results]').textContent = count
      ? count + (count === 1 ? ' actividad disponible' : ' actividades disponibles')
      : (query ? 'Sin coincidencias. Prueba otro código o nombre.' : 'No hay actividades activas en el catálogo.');
  }

  function syncFields(form) {
    const picker = form.querySelector('[data-choose]');
    const coded = form === forms.topic || form.elements.kind.value === 'activity';
    form.querySelector('[data-code]').hidden = picker.disabled = !coded;
    form.querySelector('[data-search]').disabled = !coded;
    if (form === forms.event) {
      const highlight = form.elements.kind.value === 'golden';
      form.querySelector('[data-highlight]').hidden = !highlight;
      form.querySelector('[data-name-label]').textContent = highlight ? 'Texto para destacar' : 'Actividad, tema o aviso';
      form.elements.name.placeholder = highlight ? 'Escribe el texto que aparecerá en el calendario' : 'Describe la actividad o el aviso';
      syncRepeat();
    }
  }

  all('.wp-tabs button').forEach(btn => btn.addEventListener('click', () => {
    const next = btn.dataset.tab;
    if (next === tab || busy || !warn()) return;
    if (data) reset(tab === 'calendar' ? forms.event : tab === 'topics' ? forms.topic : forms.settings);
    showTab(next);
  }));
  all('[data-date]').forEach(btn => btn.addEventListener('click', () => {
    if (busy || Number(btn.dataset.date) === day || !warn()) return;
    if (data) reset(forms.event);
    showDay(Number(btn.dataset.date));
  }));
  all('[data-filter]').forEach(btn => btn.addEventListener('click', () => showService(btn.dataset.filter)));

  async function save(action, fields = {}) {
    if (busy) return;
    busy = true;
    root.setAttribute('aria-busy', 'true');
    error.hidden = true;
    try {
      const body = {
        year: Number(root.dataset.year), month: Number(root.dataset.month),
        revision: Number(root.dataset.revision), ...fields,
      };
      const res = await fetch('/ui/plan-trabajo/' + action, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': root.dataset.csrf},
        body: JSON.stringify(body), redirect: 'error',
      });
      const result = await res.json();
      if (!res.ok || !result.result) {
        error.querySelector('a').hidden = ![403, 409].includes(res.status);
        throw new Error(typeof result.detail === 'string' ? result.detail : 'Revisa los datos del plan.');
      }
      const query = new URLSearchParams({year: body.year, month: body.month, day: fields.day || day, result: result.result});
      if (action !== 'publish') {
        query.set('edit', 'true');
        query.set('tab', tab);
        if (tab === 'topics') query.set('service', forms.topic.querySelector('[data-choose]').selectedOptions[0]?.dataset.serviceKey || find('[data-filter][aria-pressed=true]').dataset.filter);
      }
      dirty = false;
      window.location.replace('/ui/plan-trabajo?' + query);
    } catch (e) {
      const failed = e instanceof TypeError || e instanceof SyntaxError;
      error.querySelector('span').textContent = failed
        ? 'No se pudo confirmar el cambio. Actualiza el plan y comprueba tu sesión.' : e.message;
      if (failed) error.querySelector('a').hidden = false;
      error.hidden = false;
      error.scrollIntoView({block: 'center'});
      busy = false;
      root.removeAttribute('aria-busy');
    }
  }

  find('[data-copy]')?.addEventListener('click', () => save('copy'));
  if (data) {
    all('form[data-action]').forEach(form => {
      const action = form.dataset.action;
      forms[action] = form;
      form.addEventListener('input', e => {
        if (!e.target.matches('[data-search]')) dirty = true;
      });
      form.addEventListener('submit', e => {
        e.preventDefault();
        const input = new FormData(form);
        if (action === 'settings') {
          save(action, {value: input.get('value'), pay: input.getAll('pay').map(Number), check: input.getAll('check').map(Number)});
          return;
        }
        const picker = form.querySelector('[data-choose]');
        const fields = {name: input.get('name')};
        if (!picker.disabled) fields.activity_code_id = Number(picker.selectedOptions[0].dataset.topicId || picker.value);
        if (form.dataset.index) fields.index = Number(form.dataset.index);
        if (action === 'event') Object.assign(fields, {
          day: fields.index === undefined ? day : Number(input.get('day')),
          kind: input.get('kind'), repeat: input.has('repeat'),
        });
        save(action, fields);
      });
      if (action === 'settings') return;
      const picker = form.querySelector('[data-choose]');
      const search = form.querySelector('[data-search]');
      if (action === 'event') addTopicChoices(picker);
      search.addEventListener('input', () => filterCatalog(form));
      search.addEventListener('keydown', e => {
        if (e.key === 'Enter') {
          e.preventDefault();
          picker.focus();
        }
      });
      filterCatalog(form);
      picker.addEventListener('change', () => {
        syncFields(form);
        const suggested = picker.selectedOptions[0]?.dataset.name || '';
        if (action === 'event' || !form.elements.name.value) form.elements.name.value = suggested;
      });
      if (action === 'event') {
        form.elements.kind.addEventListener('change', () => {
          const option = form.elements.kind.selectedOptions[0];
          form.elements.name.value = option.value === 'last' ? option.textContent : '';
          picker.value = '';
          search.value = '';
          filterCatalog(form);
          syncFields(form);
        });
      }
      form.querySelector('[data-reset]').addEventListener('click', () => reset(form));
      form.querySelector('[data-remove]').addEventListener('click', () => {
        if (window.confirm('¿Eliminar esta entrada del borrador?')) save('remove-' + action, {index: Number(form.dataset.index)});
      });
    });
    all('[data-edit]').forEach(btn => btn.addEventListener('click', () => {
      if (busy || !warn()) return;
      const i = Number(btn.dataset.edit);
      const isEvent = tab === 'calendar';
      const form = isEvent ? forms.event : forms.topic;
      reset(form, (isEvent ? data.events : data.topics)[i], i);
      form.elements.name.focus();
    }));
    find('[data-new]').addEventListener('click', () => {
      if (!warn()) return;
      reset(forms.event);
      forms.event.elements.kind.focus();
    });
    all('button[data-action]').forEach(btn => btn.addEventListener('click', () => {
      const publish = btn.dataset.action === 'publish';
      if (publish && dirty) {
        window.alert('Guarda o cancela los cambios antes de publicar.');
        return;
      }
      if (window.confirm(publish ? '¿Publicar el plan y avisar a todos los residenciales de Faro?'
        : '¿Descartar el borrador compartido de este mes? El plan publicado se conserva.')) save(btn.dataset.action);
    }));
    window.addEventListener('beforeunload', e => {
      if (dirty) { e.preventDefault(); e.returnValue = true; }
    });
  }
  showDay(day);
  showTab(tab);
  const service = new URLSearchParams(location.search).get('service');
  showService(Array.from(all('[data-filter]')).some(btn => btn.dataset.filter === service) ? service : (find('[data-service]')?.dataset.service || '1A'));
})();
