(() => {
  "use strict";

  const snapshot = JSON.parse(document.getElementById("sv-cube").textContent);
  const byId = (id) => document.getElementById(id);
  const form = byId("sv-filters");
  const number = new Intl.NumberFormat("es-PR");
  const percentage = new Intl.NumberFormat("es-PR", {
    style: "percent", minimumFractionDigits: 2, maximumFractionDigits: 2,
  });
  const dateFormat = new Intl.DateTimeFormat("es-PR", {
    day: "numeric", month: "short", year: "numeric", timeZone: "UTC",
  });
  const loadFormat = new Intl.DateTimeFormat("es-PR", {
    dateStyle: "medium", timeStyle: "short", timeZone: "America/Puerto_Rico",
  });
  const monthNames = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"];
  const questionLabels = ["Servicio recibido", "Atención del personal", "Experiencia general"];
  const responseLabels = ["Satisfecho", "Poco satisfecho", "No estoy satisfecho"];
  const responseStyles = ["survey-favorable", "survey-low", "survey-unhappy"];
  const groupLabels = { site: snapshot.sites, area: snapshot.areas, age: snapshot.ages };
  const groupPrompts = { site: "Todos los residenciales", area: "Todas las áreas", age: "Todos los grupos" };
  const rowsPerPage = 4;

  // Each cell begins with its four filter dimensions and then three counts per question.
  const cells = snapshot.cells.map((cell) => {
    const [month, site, areaMask, age] = cell;
    const answers = cell.slice(4, 13);
    const valid = answers[6] + answers[7] + answers[8];
    return { month, site, areaMask, age, answers, favorable: answers[6], valid, count: cell[13] ?? valid };
  });
  const availableMonths = [...new Set(cells.map((row) => row.month).filter(Boolean))].sort();
  const years = [...new Set(availableMonths.map((key) => key.slice(0, 4)))];
  const initialYear = years.at(-1) || "";
  let selection;
  let filtered = [];
  let monthly = new Map();
  let trendMonths = [];
  let groups = [];
  let page = 0;
  const sitesPerPage = 6;
  let sitePage = 0;
  let siteProfile = { entries: [], base: 0 };

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function percent(favorable, total) {
    return total ? percentage.format(favorable / total) : "—";
  }

  function responseBase(favorable, valid, count) {
    if (valid === count) return number.format(favorable) + " de " + number.format(count) + " encuestas";
    const answers = valid ? number.format(favorable) + " de " + number.format(valid) + " respuestas válidas"
      : "0 respuestas válidas";
    return answers + " · " + number.format(count) + " encuestas";
  }

  function monthLabel(key) {
    return monthNames[Number(key.slice(5)) - 1] + " " + key.slice(0, 4);
  }

  function displayDate(id, formatter, suffix = "") {
    const time = byId(id);
    const date = new Date(time.dateTime);
    if (Number.isFinite(date.getTime())) time.textContent = formatter.format(date) + suffix;
  }

  function setupFilters() {
    form.elements.year.add(new Option("Todo el historial", ""));
    for (const year of [...years].reverse()) form.elements.year.add(new Option(year, year));
    form.elements.year.add(new Option("Fecha por revisar", "review"));
    form.elements.month.add(new Option("Todos", ""));
    monthNames.forEach((name, index) => {
      form.elements.month.add(new Option(name, String(index + 1).padStart(2, "0")));
    });
    for (const [key, labels] of Object.entries(groupLabels)) {
      form.elements[key].add(new Option(groupPrompts[key], ""));
      labels.forEach((label, index) => form.elements[key].add(new Option(label, String(index))));
    }
    form.elements.year.value = initialYear;
  }

  function selectPeriod() {
    const reviewing = form.elements.year.value === "review";
    form.elements.month.disabled = reviewing;
    if (reviewing) form.elements.month.value = "";
  }

  function matches(period, siteIndex, areaMask, ageIndex) {
    const { year, month, site, area, age } = selection;
    if (year === "review" && period) return false;
    if (year && year !== "review" && period.slice(0, 4) !== year) return false;
    if (month && period.slice(5) !== month) return false;
    if (site !== "" && siteIndex !== Number(site)) return false;
    if (age !== "" && ageIndex !== Number(age)) return false;
    return area === "" || Boolean(areaMask & (1 << Number(area)));
  }

  function renderQuestions(sums, surveys) {
    const container = byId("sv-dist");
    container.replaceChildren();
    questionLabels.forEach((label, index) => {
      const counts = sums.slice(index * 3, index * 3 + 3);
      const total = counts.reduce((sum, value) => sum + value, 0);
      const row = element("div", "survey-question");
      const stack = element("div", "survey-stack");
      stack.setAttribute("aria-hidden", "true");
      counts.forEach((value, answer) => {
        const segment = element("span", responseStyles[answer]);
        segment.style.width = (total ? value * 100 / total : 0) + "%";
        stack.append(segment);
      });
      const details = element("small", "survey-rating-values");
      counts.forEach((count, answer) => {
        details.append(element("span", "", responseLabels[answer] + " " + number.format(count) + " (" + percent(count, total) + ")"));
      });
      let base = number.format(total) + " respuestas válidas de " + number.format(surveys) + " encuestas";
      if (total < surveys) base += " · " + number.format(surveys - total) + " «Sin respuesta»";
      row.append(element("strong", "", label), stack, element("b", "", percent(counts[0], total)),
        details, element("small", "", base));
      container.append(row);
    });
  }

  function byFrequency(a, b) {
    return b.count - a.count || a.label.localeCompare(b.label, "es") || a.index - b.index;
  }

  function drawDistribution(id, entries, scale, showPercent, emptyMessage) {
    const container = byId("sv-profile-" + id);
    container.replaceChildren();
    if (!entries.length) {
      container.append(element("p", "survey-empty", emptyMessage));
      return;
    }
    const list = element("ul", "survey-profile-list");
    for (const { label, count } of entries) {
      const item = element("li");
      const heading = element("div", "survey-group-heading");
      const amount = number.format(count) + (showPercent ? " · " + percent(count, scale) : "");
      heading.append(element("span", "", label), element("strong", "", amount));
      const track = element("div", "survey-track");
      track.setAttribute("aria-hidden", "true");
      const bar = element("span");
      bar.style.width = (scale ? count * 100 / scale : 0) + "%";
      track.append(bar);
      item.append(heading, track);
      list.append(item);
    }
    container.append(list);
  }

  function renderSitePage() {
    const { entries, base } = siteProfile;
    const start = sitePage * sitesPerPage;
    const end = Math.min(start + sitesPerPage, entries.length);
    drawDistribution("site", entries.slice(start, end), base, true, "Sin respuestas de residencial para esta selección.");
    byId("sv-site-paging").textContent = entries.length
      ? "Categorías " + (start + 1) + "–" + end + " de " + entries.length : "0 categorías";
    byId("sv-site-prev").disabled = start === 0;
    byId("sv-site-next").disabled = end >= entries.length;
  }

  function renderProfiles(total) {
    for (const [key, labels] of Object.entries(groupLabels)) {
      const entries = labels.map((label, index) => ({ label, index, count: 0 }));
      let base = 0;
      let multiple = 0;
      for (const row of filtered) {
        if (key === "area") {
          let marked = 0;
          for (const entry of entries) {
            if (entry.label !== "Sin informar" && (row.areaMask & (1 << entry.index))) {
              entry.count += row.count;
              marked++;
            }
          }
          if (marked) base += row.count;
          if (marked > 1) multiple += row.count;
        } else {
          const entry = entries[row[key]];
          if (entry.label !== "Sin informar") {
            entry.count += row.count;
            base += row.count;
          }
        }
      }
      const summary = number.format(base) + " de " + number.format(total) + " encuestas con respuesta · " + number.format(total - base) + " sin informar";
      let note = "";
      if (key === "area") {
        note = " · " + number.format(multiple) + " con varias áreas. Cada selección cuenta en su área.";
      } else {
        const multiLabel = key === "age" ? "Más de un rango" : "Más de un residencial";
        const multiCount = entries.find((entry) => entry.label === multiLabel)?.count || 0;
        if (multiCount) note = " · " + number.format(multiCount) + (key === "age" ? " con más de un rango" : " con más de un residencial");
      }
      byId("sv-profile-" + key + "-base").textContent = summary + note;
      // Include zero-count options for comparison, but omit unrelated sites or ages when filtered.
      const visible = base ? entries.filter((entry) => entry.label !== "Sin informar"
        && (key === "area" || selection[key] === "" || Number(selection[key]) === entry.index)).sort(byFrequency) : [];
      if (key === "site") {
        siteProfile = { entries: visible, base };
        sitePage = 0;
        renderSitePage();
      } else {
        drawDistribution(key, visible, base, true, "Sin respuestas a esta pregunta para la selección actual.");
      }
    }
  }

  function renderTopics(total) {
    const base = byId("sv-profile-topic-base");
    if (!Array.isArray(snapshot.topics) || !Array.isArray(snapshot.topic_counts)) {
      base.textContent = "La versión de los datos corresponde a una carga anterior.";
      drawDistribution("topic", [], 0, false, "Un administrador de Faro puede volver a cargar el Excel completo para habilitar esta gráfica.");
      return;
    }
    const entries = snapshot.topics.map((label, index) => ({ label, index, count: 0 }));
    const reviewFrom = snapshot.topic_review_from ?? entries.length;
    let withTopic = 0;
    let pending = 0;
    for (const [month, site, areaMask, age, topic, count] of snapshot.topic_counts) {
      if (!entries[topic] || !matches(month, site, areaMask, age)) continue;
      entries[topic].count += count;
      withTopic += count;
      if (topic >= reviewFrom) pending += count;
    }
    const top = entries.filter((entry) => entry.count > 0).sort(byFrequency).slice(0, 10);
    base.textContent = number.format(withTopic) + " de " + number.format(total) + " encuestas con tema"
      + (pending ? " · " + number.format(pending) + " con tema por identificar. Cada número de «Tema por revisar» identifica un tema distinto dentro de esta carga." : ".")
      + " Ordenados por cantidad de encuestas.";
    drawDistribution("topic", top, top[0]?.count || 0, false,
      total ? "Ninguna encuesta de esta selección tiene un tema registrado." : "Sin encuestas para esta selección.");
  }

  function groupResults() {
    const mode = byId("sv-group").value;
    const totals = groupLabels[mode].map((label) => ({ label, favorable: 0, valid: 0, count: 0 }));
    for (const row of filtered) {
      const add = (index) => {
        totals[index].favorable += row.favorable;
        totals[index].valid += row.valid;
        totals[index].count += row.count;
      };
      if (mode === "area") {
        totals.forEach((group, index) => {
          const included = row.areaMask & (1 << index);
          if (included && (selection.area === "" || Number(selection.area) === index)) add(index);
        });
      } else {
        add(row[mode]);
      }
    }
    groups = totals.filter((group) => group.count > 0)
      .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label, "es"));
    page = 0;
    renderPage();
  }

  function renderPage() {
    const container = byId("sv-comparison");
    const start = page * rowsPerPage;
    const end = Math.min(start + rowsPerPage, groups.length);
    container.replaceChildren();
    for (const group of groups.slice(start, end)) {
      const row = element("div", "survey-group-row");
      const heading = element("div", "survey-group-heading");
      heading.append(element("span", "", group.label), element("strong", "", percent(group.favorable, group.valid)));
      const track = element("div", "survey-track");
      track.setAttribute("aria-hidden", "true");
      const bar = element("span");
      bar.style.width = (group.valid ? group.favorable * 100 / group.valid : 0) + "%";
      track.append(bar);
      row.append(heading, track,
        element("small", "", responseBase(group.favorable, group.valid, group.count)));
      container.append(row);
    }
    if (!groups.length) container.append(element("p", "survey-empty", "Sin encuestas para esta selección."));
    byId("sv-paging").textContent = groups.length
      ? (start + 1) + "–" + end + " de " + groups.length + " grupos · por cantidad de encuestas"
      : "0 grupos";
    byId("sv-prev").disabled = start === 0;
    byId("sv-next").disabled = end >= groups.length;
  }

  function calendarMonths() {
    if (selection.year === "review" || !availableMonths.length) return [];
    const start = selection.year ? selection.year + "-01" : availableMonths[0];
    const priorYear = selection.year && selection.year < years.at(-1);
    const end = priorYear ? selection.year + "-12" : availableMonths.at(-1);
    const months = [];
    for (let year = Number(start.slice(0, 4)); year <= Number(end.slice(0, 4)); year++) {
      for (let month = 1; month <= 12; month++) {
        const part = String(month).padStart(2, "0");
        const key = year + "-" + part;
        if (key >= start && key <= end && (!selection.month || part === selection.month)) months.push(key);
      }
    }
    return months;
  }

  function setupTrend() {
    const control = byId("sv-inspect");
    const previous = control.value;
    trendMonths = calendarMonths();
    control.replaceChildren();
    for (const key of trendMonths) control.add(new Option(monthLabel(key), key));
    control.disabled = !trendMonths.length;
    if (trendMonths.length) {
      control.value = trendMonths.includes(previous) ? previous
        : trendMonths.filter((month) => monthly.has(month)).at(-1) || trendMonths.at(-1);
    } else {
      control.add(new Option("Sin meses con datos", ""));
    }
    drawTrend();
  }

  function svgElement(name, attributes, text) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function drawTrend() {
    const plot = byId("sv-trend-plot");
    const detail = byId("sv-trend-detail");
    const metric = byId("sv-metric");
    const selected = byId("sv-inspect").value;
    const rate = metric.value === "rate";
    plot.replaceChildren();
    detail.textContent = "";
    plot.setAttribute("aria-label", metric.selectedOptions[0].text + " por mes del servicio");
    if (!trendMonths.length) {
      plot.append(element("p", "survey-empty", "Sin encuestas con fecha de servicio en esta selección."));
      return;
    }
    const series = trendMonths.map((month) => {
      const result = monthly.get(month);
      if (!rate) return result?.count || 0;
      return result?.valid ? 100 * result.favorable / result.valid : null;
    });
    const point = monthly.get(selected);
    const summary = point ? responseBase(point.favorable, point.valid, point.count) : "0 encuestas";
    const satisfaction = point?.valid ? percent(point.favorable, point.valid) + " satisfecho · " : "";
    detail.textContent = monthLabel(selected) + " · " + satisfaction + summary + ".";
    const values = series.filter((value) => value !== null);
    if (!values.length) {
      plot.append(element("p", "survey-empty", "Sin respuestas válidas para calcular la satisfacción general del período."));
      return;
    }
    const width = Math.max(180, plot.clientWidth);
    const top = 16, bottom = 140, left = 43, right = width - 18;
    const lower = rate ? Math.max(0, Math.floor((Math.min(...values) - 1) / 5) * 5) : 0;
    const upper = rate ? 100 : Math.max(2, Math.ceil(Math.max(...values) / 2) * 2);
    const gap = (right - left) / series.length;
    const x = (index) => left + gap * (index + .5);
    const y = (value) => bottom - (value - lower) / (upper - lower) * (bottom - top);
    const svg = svgElement("svg", { viewBox: "0 0 " + width + " 171", "aria-hidden": true });
    for (const value of [lower, (lower + upper) / 2, upper]) {
      const position = y(value);
      svg.append(svgElement("line", { x1: left, y1: position, x2: right, y2: position, stroke: "#dce7eb" }),
        svgElement("text", { x: left - 6, y: position + 4, "text-anchor": "end" },
          number.format(value) + (rate ? "%" : "")));
    }
    const tickCount = Math.min(series.length, Math.max(2, Math.floor((right - left) / 57)));
    for (let tick = 0; tick < tickCount; tick++) {
      const index = Math.round(tick * (series.length - 1) / Math.max(1, tickCount - 1));
      const month = trendMonths[index];
      const label = monthNames[Number(month.slice(5)) - 1].slice(0, 3).toLowerCase()
        + (selection.year ? "" : " " + month.slice(2, 4));
      const anchor = tickCount === 1 ? "middle" : tick === 0 ? "start" : tick === tickCount - 1 ? "end" : "middle";
      svg.append(svgElement("text", { x: x(index), y: 163, "text-anchor": anchor }, label));
    }
    if (rate) {
      const segments = series.map((value, index) => {
        if (value === null) return "";
        const command = index === 0 || series[index - 1] === null ? "M" : "L";
        return command + x(index) + " " + y(value);
      });
      svg.append(svgElement("path", {
        d: segments.join(" "), fill: "none", stroke: "var(--faro-teal-dark)", "stroke-width": 2.6,
      }));
    }
    series.forEach((value, index) => {
      if (value === null) return;
      const month = trendMonths[index];
      const fill = month === selected ? "var(--faro-navy)" : "var(--faro-teal-dark)";
      const barWidth = Math.min(30, gap * .64);
      const mark = rate
        ? svgElement("circle", { cx: x(index), cy: y(value), r: month === selected ? 4.5 : 3, fill })
        : svgElement("rect", { x: x(index) - barWidth / 2, y: y(value), width: barWidth, height: bottom - y(value), rx: 2, fill });
      mark.classList.add("survey-point");
      mark.addEventListener("click", () => {
        byId("sv-inspect").value = month;
        drawTrend();
      });
      svg.append(mark);
    });
    plot.append(svg);
  }

  function render() {
    selection = Object.fromEntries(new FormData(form));
    // Disabled controls are omitted from FormData when reviewing dates.
    selection.month = selection.month || "";
    filtered = cells.filter((row) => matches(row.month, row.site, row.areaMask, row.age));
    const sums = Array(9).fill(0);
    let pending = 0;
    let total = 0;
    monthly = new Map();
    for (const row of filtered) {
      total += row.count;
      row.answers.forEach((count, index) => { sums[index] += count; });
      if (row.month) {
        const previous = monthly.get(row.month) || { favorable: 0, valid: 0, count: 0 };
        previous.favorable += row.favorable;
        previous.valid += row.valid;
        previous.count += row.count;
        monthly.set(row.month, previous);
      } else {
        pending += row.count;
      }
    }
    const valid = sums[6] + sums[7] + sums[8];
    byId("sv-total").textContent = number.format(total);
    byId("sv-pct").textContent = percent(sums[6], valid);
    byId("sv-fraction").textContent = responseBase(sums[6], valid, total);
    byId("sv-low").textContent = number.format(sums[7] + sums[8]);
    const scope = [form.elements.year.selectedOptions[0].text];
    for (const key of ["month", "site", "area", "age"]) {
      if (selection[key]) scope.push(form.elements[key].selectedOptions[0].text);
    }
    if (pending && selection.year !== "review") scope.push(number.format(pending) + " con fecha por revisar");
    byId("sv-active").textContent = scope.join(" · ");
    renderQuestions(sums, total);
    groupResults();
    setupTrend();
    renderProfiles(total);
    renderTopics(total);
  }

  displayDate("sv-imported", loadFormat, " (Puerto Rico)");
  displayDate("sv-submitted", dateFormat);
  setupFilters();
  form.elements.year.addEventListener("change", selectPeriod);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    render();
  });
  form.addEventListener("reset", (event) => {
    event.preventDefault();
    for (const select of form.querySelectorAll("select")) select.value = "";
    form.elements.year.value = initialYear;
    selectPeriod();
    render();
  });
  byId("sv-metric").addEventListener("change", drawTrend);
  byId("sv-inspect").addEventListener("change", drawTrend);
  byId("sv-group").addEventListener("change", groupResults);
  byId("sv-prev").addEventListener("click", () => { page--; renderPage(); });
  byId("sv-next").addEventListener("click", () => { page++; renderPage(); });
  byId("sv-site-prev").addEventListener("click", () => { sitePage--; renderSitePage(); });
  byId("sv-site-next").addEventListener("click", () => { sitePage++; renderSitePage(); });
  render();
  if (typeof ResizeObserver !== "undefined") {
    let previousWidth = byId("sv-trend-plot").clientWidth;
    new ResizeObserver(([entry]) => {
      const width = Math.round(entry.contentRect.width);
      if (width !== previousWidth) {
        previousWidth = width;
        drawTrend();
      }
    }).observe(byId("sv-trend-plot"));
  }
})();
