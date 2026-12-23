"use strict";

const get = id => document.getElementById(id);
const tabs = [...document.querySelectorAll("[data-view]")];
const timezone = "Europe/Kyiv";
const clock = new Intl.DateTimeFormat("uk-UA", {timeZone: timezone, hour: "2-digit", minute: "2-digit"});
const dateLabel = new Intl.DateTimeFormat("uk-UA", {timeZone: "UTC", weekday: "long", day: "numeric", month: "long", year: "numeric"});
const monthLabel = new Intl.DateTimeFormat("uk-UA", {timeZone: "UTC", month: "long", year: "numeric"});
const utcDay = date => new Date(date + "T00:00:00Z");
const escapeText = text => String(text ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[ch]);
const span = seconds => `${Math.floor(seconds / 3600)}:${String(Math.floor(seconds / 60) % 60).padStart(2, "0")}`;
const hhmm = seconds => clock.format(seconds * 1000);
const roleLabels = new Map([["master", "Майстер"], ["foreman", "Бригадир"], ["helper", "Підсобник"], ["admin", "Адмін"]]);
const goalNumber = new Intl.NumberFormat("uk-UA", {maximumFractionDigits: 2});
let view = "day", data, dataFor, fetchedAt = 0, generation = 0;
let goalsVisible = true;
let teamsMode = false;
const isDaily = () => view === "day" || view === "yesterday";

function until(row, now) {
  return Math.max(row.start ?? 0, row.end ?? row.pending_end ?? (row.state === "stale" ? row.seen : now));
}

function breaks(row, now) {
  const end = until(row, now);
  return [...row.breaks, ...(row.open_break === null || row.open_break > end ? [] : [[row.open_break, end]])]
    .map(([a,b]) => [Math.max(a, row.start), Math.min(b, end)]).filter(([a,b]) => b > a)
    .sort((a,b) => a[0]-b[0]).reduce((out, item) => {
      const last = out.at(-1);
      if (last && last[1] >= item[0]) last[1] = Math.max(last[1], item[1]); else out.push(item);
      return out;
    }, []);
}

function worked(row, now) {
  return row.worked ?? Math.max(0, until(row, now) - row.start - breaks(row, now).reduce((sum,[a,b]) => sum + b - a, 0));
}

function workWindows(row, now, duty = false) {
  const end = until(row, now);
  const active = duty ? row.foreman_work_start : row.general_work_start;
  const intervals = duty ? row.foreman_work : row.general_work;
  const windows = !duty && /^загальні роботи$/iu.test((row.capture || "").trim()) && row.start !== null
    ? [[row.start, end]]
    : [...(intervals || []), ...(active == null ? [] : [[active,end]])];
  return windows.map(([a,b]) => [Math.max(row.start ?? a,a), Math.min(end,b)])
    .filter(([a,b]) => b > a).sort((a,b) => a[0] - b[0]).reduce((out, [a,b]) => {
      if (out.length && a <= out.at(-1)[1]) out.at(-1)[1] = Math.max(out.at(-1)[1],b);
      else out.push([a,b]);
      return out;
    }, []);
}

function windowTime(row, now, duty = false) {
  const recorded = duty ? row.foreman_seconds : row.general_work_seconds;
  if (recorded != null) return Math.min(recorded, worked(row, now));
  if (!duty && /^загальні роботи$/iu.test((row.capture || "").trim())) return worked(row, now);
  if (duty && !row.foreman_work && row.foreman_work_start == null) return 0;
  const pauses = breaks(row, now);
  const secs = workWindows(row, now, duty).reduce((sum,[a,b]) => sum + b - a -
    pauses.reduce((elapsed,[x,y]) => elapsed + Math.max(0, Math.min(b,y)-Math.max(a,x)), 0), 0);
  return Math.max(0, Math.min(secs, worked(row, now)));
}

function groupPeople(rows, now) {
  const grouped = new Map();
  for (const row of rows) {
    const person = grouped.get(row.person) || {name:row.name, role:"", start:Infinity, work:0, general:0, duty:0, shifts:[]};
    if (roleLabels.has(row.role) && (!person.role || row.role === "admin")) person.role = row.role;
    person.start = Math.min(person.start, row.start ?? Infinity);
    person.work += worked(row, now);
    const general = windowTime(row, now);
    person.general += general;
    person.duty += Math.min(general, windowTime(row, now, true));
    person.shifts.push(row);
    grouped.set(row.person, person);
  }
  return [...grouped.values()];
}

function peopleRows(people, compare, renderRow) {
  return people.sort((a,b) => Number(a.role === "admin") - Number(b.role === "admin") || compare(a,b))
    .map((person, index) => {
      const separator = person.role === "admin" && people[index-1]?.role !== "admin" ? " admin-separator" : "";
      const roleClass = person.role ? ` role-${person.role}` : "";
      const name = `<strong>${escapeText(person.name)}</strong>` +
        (person.role === "admin" ? ' <span class="admin-label">Адмін</span>' : "");
      return `<div class="grid row${roleClass}${separator}">${renderRow(person, name)}</div>`;
    }).join("");
}

function allocationNote(person, captures = null) {
  if (!person.general && !captures) return "";
  const portion = seconds => `<b>${span(seconds)}</b>` +
    (person.duty ? ` · ${goalNumber.format(Math.round(1000 * seconds / person.work) / 10)}%` : "");
  const regular = captures ? [...captures].map(([name, seconds]) =>
    `<span${name.startsWith("Допомога · ") ? ' class="assist-label"' : ""}>${escapeText(name)}: ${portion(seconds)}</span>`).join("") :
    `<span>На захватці: ${portion(person.work-person.general)}</span>`;
  return `<div class="allocation-note">${regular}` +
    (person.duty ? `<span class="duty-label">Бригадир: ${portion(person.duty)}</span>` : "") +
    (person.general > person.duty ? `<span class="general-label">Загальні роботи: ${portion(person.general-person.duty)}</span>` : "") +
    "</div>";
}

function goalTitles(person) {
  const titles = [...new Set(person.shifts.flatMap(row => row.goal_titles || []))];
  if (!titles.length) return data.goals_available
    ? '<div class="task-strip empty">Ціль не вказано</div>' : "";
  const label = titles.length === 1 ? "Ціль" : "Цілі";
  return `<details class="task-strip public-goals" data-person="${escapeText(person.shifts[0].person)}">` +
    `<summary><b>${label}:</b> ${escapeText(titles.join(" · "))}</summary></details>`;
}

function timeline(rows, day, now) {
  const start = data.dates[day], nextDay = Object.keys(data.dates).find(d => d > day), end = data.dates[nextDay];
  const localHour = seconds => Number(hhmm(seconds).split(":")[0]);
  const valid = rows.filter(row => row.start !== null && until(row,now) > start && row.start < end);
  const startHours = valid.map(row => row.start < start ? 0 : localHour(row.start));
  const endHours = valid.map(row => until(row,now) >= end ? 24 : localHour(until(row,now)) + 1);
  const lowerHour = Math.max(0, Math.min(7, ...startHours));
  const upperHour = Math.min(24, Math.max(19, ...endHours));
  const lower = start + lowerHour * 3600;
  const upper = Math.max(lower + 3600, upperHour === 24 ? end : Math.min(end, start + upperHour * 3600));
  const point = t => Math.max(0, Math.min(100, (t - lower) / (upper - lower) * 100));
  const markers = [];
  const step = upper - lower > 16 * 3600 ? 3 : 2;
  for (let h = lowerHour + 1; h < upperHour; h += step) {
    const t = start + h * 3600;
    if (t < upper) markers.push(`<span style="left:${point(t)}%">${hhmm(t)}</span>`);
  }
  const compare = (a,b) =>
    (get("sort").value === "work" ? b.work-a.work : 0) || a.start-b.start || a.name.localeCompare(b.name, "uk");
  return `<div class="grid axis"><span>Працівник</span><div class="ticks">${markers.join("")}</div><span class="number">Чистий час</span></div>` +
    peopleRows(groupPeople(rows, now), compare, (person, name) => {
      const segments = [];
      const split = person.shifts.some(row => row.capture_spans);
      const byCapture = split ? new Map() : null;
      const credit = (name, seconds) => byCapture.set(name, (byCapture.get(name) || 0) + seconds);
      const add = (a,b,kind, capture = "") => { if (b > a) segments.push([a,b,kind,capture]); };
      for (const row of person.shifts) {
        const from = Math.max(row.start ?? end, lower), to = Math.min(until(row, now), upper);
        const spanName = (name, i) => row.assists?.[i] ? `Допомога · ${row.assists[i]} · ${name}` : name;
        const general = workWindows(row, now);
        const duty = workWindows(row, now, true);
        if (split && !row.capture_spans && row.capture && worked(row, now) > windowTime(row, now)) {
          credit(row.capture, worked(row, now) - windowTime(row, now));
        }
        if (row.capture_spans && row.end != null) {
          row.capture_spans.forEach(([name,,,seconds], i) => credit(spanName(name, i), seconds));
        }
        const addRegular = (a,b,kind) => {
          if (!row.capture_spans) return add(a,b,kind,row.capture);
          for (const [i,[name,start,end]] of row.capture_spans.entries()) {
            const x = Math.max(start,a), y = Math.min(end ?? b,b);
            if (y <= x) continue;
            add(x,y,row.assists?.[i] ? "assist" : kind,spanName(name, i));
            if (row.end == null) credit(spanName(name, i), y-x);
          }
        };
        const addGeneral = (a,b,kind) => {
          let last = a;
          for (const [x,y] of duty) {
            const start = Math.max(last,x), end = Math.min(b,y);
            if (end <= start) continue;
            add(last,start,kind); add(start,end,"duty");
            last = end;
          }
          add(last,b,kind);
        };
        const addWork = (a,b,kind) => {
          let last = a;
          for (const [x,y] of general) {
            const start = Math.max(last,x), end = Math.min(b,y);
            if (end <= start) continue;
            addRegular(last,start,kind); addGeneral(start,end,kind === "unknown" ? "general-unknown" : "general");
            last = end;
          }
          addRegular(last,b,kind);
        };
        if (!row.detailed) addWork(from,to,"unknown");
        else {
          let last = from;
          for (const [a,b] of breaks(row,now)) {
            const x = Math.max(from,a), y = Math.min(to,b);
            if (y <= x) continue;
            addWork(last,x,"work"); add(x,y,"pause"); last = y;
          }
          addWork(last,to,"work");
        }
      }
      const active = person.shifts.find(row => row.state === "open");
      const switching = active?.general_work_start != null;
      const state = active?.pending_end != null ? "Очікує звіту · " + hhmm(active.pending_end)
        : active ? active.open_break !== null ? "На перерві" : active.foreman_work_start != null ? "Бригадир" : switching ? "На загальних роботах" : "На зміні"
        : person.shifts.some(row => row.state === "stale") ? "Немає зв’язку" : "Завершено";
      const captures = switching ? "Загальні роботи" : split ? active?.capture :
        [...new Set(person.shifts.map(row => row.capture).filter(Boolean))].join(", ");
      const tags = {work:"Робота",assist:"Робота",pause:"Перерва",unknown:"Без деталізації",general:"Загальні роботи",
                    duty:"Бригадирська робота", "general-unknown":"Загальні роботи · без деталізації"};
      const label = (a,b,k,capture) => `${tags[k]}${capture ? ` · ${capture}` : ""}: ${hhmm(a)}–${hhmm(b)}`;
      const intervals = segments.map(([a,b,k,capture]) => label(a,b,k,capture)).join("; ");
      const description = [roleLabels.get(person.role), intervals || "Години без часу початку й кінця"].filter(Boolean).join(". ");
      const track = segments.map(([a,b,k,capture]) => `<span class="segment ${k}" style="left:${point(a)}%;width:${point(b)-point(a)}%" title="${escapeText(label(a,b,k,capture))}"></span>`).join("");
      const line = day === data.today && now > lower && now < upper ? `<span class="current" style="left:${point(now)}%"></span>` : "";
      const details = isDaily() && goalsVisible ? (data.can_view_goals ? shiftDetails(person) : goalTitles(person)) : "";
      return `<div class="name">${name}<small>${state}${captures ? " · " + escapeText(captures) : ""}</small></div><div class="track" role="img" aria-label="${escapeText(description)}">${track}${line}</div><span class="number">${span(person.work)}</span>${details}${allocationNote(person, byCapture)}`;
    });
}

function totals(rows, now, title) {
  const people = groupPeople(rows.filter(row => row.state === "closed"), now);
  if (!people.length) return `<p class="message">За цей період ще немає завершених змін.</p>`;
  const maximum = people.reduce((max, person) => Math.max(max, person.work), 1);
  const summary = peopleRows(people, (a,b) => b.work-a.work, (person, name) => {
    const regular = person.work - person.general;
    const help = person.shifts.reduce((sum, r) => sum +
      (r.capture_spans || []).reduce((n, s, i) => n + (r.assists?.[i] ? s[3] : 0), 0), 0);
    const segment = (kind, label, seconds, offset) => seconds > 0
      ? `<span class="segment ${kind}" style="left:${100*offset/maximum}%;width:${100*seconds/maximum}%" title="${label}: ${span(seconds)}"></span>`
      : "";
    const track = segment("work", "На захватці", regular - help, 0) +
      segment("assist", "Допомога команді", help, regular - help) +
      segment("duty", "Бригадирська робота", person.duty, regular) +
      segment("general", "Загальні роботи", person.general-person.duty, regular+person.duty);
    return `<div class="name">${name}</div><div class="track">${track}</div><span class="number">${span(person.work)}</span>${allocationNote(person)}`;
  });
  return `<section class="summary"><h2>${title}</h2>${summary}</section>`;
}

const teamHours = seconds => span(seconds) + (seconds % 60 ? ":" + String(seconds % 60).padStart(2, "0") : "");
const teamTitle = group => group.name === "Поза командами" ? group.name : "Команда " + group.name;

function teamReport(summary, start, weekly, filter) {
  const groups = [...summary.teams, summary.outside];
  const selected = groups.find(g => g.name === filter);
  const days = weekly ? Array.from({length: 7}, (_, n) => {
    const d = utcDay(start);
    d.setUTCDate(d.getUTCDate() + n);
    return d.toISOString().slice(0, 10);
  }) : [];
  const weekLabels = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"];
  const columns = days.map((d, i) => `<th scope="col" class="weekday">${weekLabels[i]} ${d.slice(-2)}</th>`).join("");
  const displayed = selected ? [selected] : groups;
  const people = displayed.flatMap(g => g.members);
  const sum = (members, d) => members.reduce((n, m) => n + (m.days[d] || 0), 0);
  const cells = member => days.map(d => {
    const n = member.members ? sum(member.members, d) : member.days[d];
    return `<td class="weekday">${n == null ? '<span class="blank">·</span>' : teamHours(n)}</td>`;
  }).join("");
  const measure = (label, value) => `<div><span>${label}</span><strong>${value}</strong></div>`;
  const stats = selected
    ? measure("Людино-години", teamHours(selected.seconds)) + measure("Закриті зміни", selected.shifts) +
      measure("У складі", selected.lineup?.length ?? people.length) + measure("Працювали", people.filter(m => m.seconds).length)
    : measure("Усього за табелем", teamHours(summary.seconds)) + measure("Три команди", teamHours(summary.assigned)) +
      measure("Поза командами", teamHours(summary.outside.seconds)) + measure("Закриті зміни", summary.shifts);
  const max = Math.max(1, ...groups.map(g => g.seconds));
  const bars = (selected ? people : groups).map((g, i) => {
    const index = selected ? groups.indexOf(selected) : i;
    const name = selected ? g.name : teamTitle(g);
    const width = 100 * g.seconds / (selected ? Math.max(1, selected.seconds) : max);
    const names = g.lineup || g.members?.map(m => m.name);
    const lineup = names?.length ? `<span class="lineup">${escapeText(names.join(", "))}</span>` : "";
    return `<div class="compare tone-${index}"><span>${escapeText(name)}</span><div class="comparison">${lineup}<div class="compare-track"><i style="width:${width}%"></i></div></div><b>${teamHours(g.seconds)}</b></div>`;
  }).join("");
  const transfer = m => {
    const notes = [];
    if (m.received) notes.push("Допомога: " + teamHours(m.received));
    if (m.sent) notes.push("Іншим командам: " + teamHours(m.sent));
    return notes.length ? `<small class="assist-label">${notes.join(" · ")}</small>` : "";
  };
  const table = displayed.map(g => {
    const i = groups.indexOf(g);
    const area = g.area ? `<small class="team-area">Основна ділянка: ${escapeText(g.area)}</small>` : "";
    return `<tbody class="tone-${i}"><tr class="team-row"><th scope="row">${escapeText(teamTitle(g))}${area}</th>${cells(g)}<td>${g.shifts}</td><td>${teamHours(g.seconds)}</td></tr>` +
      g.members.map(m => `<tr><th scope="row">${escapeText(m.name)}${transfer(m)}</th>${cells(m)}<td>${m.shifts || "·"}</td><td>${teamHours(m.seconds)}</td></tr>`).join("") + "</tbody>";
  }).join("");
  const total = selected || summary;
  const footer = `<tfoot><tr><th scope="row">Разом</th>${cells({members: people})}<td>${total.shifts}</td><td>${teamHours(total.seconds)}</td></tr></tfoot>`;
  const difference = summary.seconds - summary.assigned - summary.outside.seconds;
  const daily = days.map((day, i) => {
    const detail = displayed.flatMap(g => g.members.filter(m => m.days[day] != null)
      .map(m => `<div><span>${escapeText(m.name)} · ${escapeText(g.name)}</span><b>${teamHours(m.days[day])}</b></div>`)).join("");
    return `<details><summary>${weekLabels[i]} ${day.slice(-2)}<b>${teamHours(sum(people, day))}</b></summary>${detail || "Без змін"}</details>`;
  }).join("");
  return `<section class="team-report"><div class="team-stats">${stats}</div>
    ${selected?.lineup ? `<p class="filtered-lineup"><strong>Склад:</strong> ${escapeText(selected.lineup.join(", "))}</p>` : ""}
    <div class="team-bars">${bars}</div>
    <table aria-label="Розподіл чистого часу"><thead><tr><th scope="col">Облік часу</th>${columns}<th scope="col">Зміни</th><th scope="col">Год:хв</th></tr></thead>
    ${table}${footer}</table>
    ${weekly ? `<div class="compact-days"><h2>За днями</h2>${daily}</div>` : ""}
    <p class="check-line">Звірка всього табеля · Різниця: <strong>${teamHours(difference)}</strong> · Повторів: ${summary.duplicates} · Виключено: ${summary.excluded}</p></section>`;
}

function editTeams(snapshot) {
  const groups = snapshot.team_summary.teams;
  const members = groups.flatMap(g => g.members.filter(m => m.home !== false).map(m => ({
    ...m, original: g.name, also: snapshot.team_summary.also?.[m.name] || ""
  })));
  const options = selected => groups.map(g =>
    `<option${selected === g.name ? " selected" : ""}>${escapeText(g.name)}</option>`).join("");
  const date = snapshot.start.split("-").reverse().join(".");
  const dialog = document.createElement("dialog");
  dialog.className = "team-editor";
  dialog.setAttribute("aria-labelledby", "edit-title");
  dialog.innerHTML = `<form>
    <header><h2 id="edit-title">Склад команд</h2>
    <p class="subtitle">З понеділка ${escapeText(date)} · до наступного переходу</p></header>
    <div class="roster-totals" aria-live="polite">${groups.map((g, i) =>
      `<div class="tone-${i}"><b>${escapeText(g.name)}</b><span>${escapeText(g.area)}</span><strong></strong></div>`).join("")}</div>
    <div class="roster-head"><span>Працівник</span><span>Де рахувати час</span><span>Також у складі</span></div>
    <div class="roster-list">${members.map(m => `<div class="roster-member">
      <span>${escapeText(m.name)} <b>${teamHours(m.seconds)}</b></span>
      <select aria-label="Команда для ${escapeText(m.name)}">${options(m.original)}</select>
      <select aria-label="Також у складі: ${escapeText(m.name)}"><option value="">Немає</option>${options(m.also)}</select>
      </div>`).join("")}</div>
    <p class="edit-status" role="status"></p>
    <footer><button type="button">Скасувати</button><button type="submit" disabled>Зберегти</button></footer>
    </form>`;
  document.body.appendChild(dialog);
  const form = dialog.querySelector("form");
  const inputs = [...form.querySelectorAll("select")];
  const totals = form.querySelectorAll(".roster-totals strong");
  const save = form.querySelector("[type=submit]");
  const status = form.querySelector(".edit-status");
  const cancel = form.querySelector("[type=button]");
  let moves, also;
  function recount() {
    moves = {};
    also = {};
    const sums = new Map(groups.map(g => [g.name, {
      seconds: g.members.reduce((n, m) => n + (m.received || 0), 0), count: 0
    }]));
    members.forEach((m, i) => {
      const input = inputs[i * 2], extra = inputs[i * 2 + 1], target = sums.get(input.value);
      if (extra.value === input.value) extra.value = "";
      for (const option of extra.options) option.disabled = option.value === input.value;
      target.seconds += m.seconds - (m.received || 0);
      target.count++;
      input.classList.toggle("moved", input.value !== m.original);
      extra.classList.toggle("moved", extra.value !== m.also);
      if (input.value !== m.original) moves[m.name] = input.value;
      if (extra.value !== m.also) also[m.name] = extra.value;
    });
    groups.forEach((g, i) => { totals[i].textContent = teamHours(sums.get(g.name).seconds); });
    const empty = [...sums.values()].some(s => !s.count);
    save.disabled = empty || !(Object.keys(moves).length || Object.keys(also).length);
    status.textContent = empty ? "У кожній команді має залишитися хоча б один учасник." :
      "За тиждень у трьох командах: " + teamHours(snapshot.team_summary.assigned);
  }
  cancel.onclick = () => dialog.close();
  dialog.onclose = () => dialog.remove();
  dialog.oncancel = e => { if (cancel.disabled) e.preventDefault(); };
  form.onchange = recount;
  form.onsubmit = async e => {
    e.preventDefault();
    if (save.disabled) return;
    save.disabled = cancel.disabled = true;
    inputs.forEach(el => { el.disabled = true; });
    try {
      await persistRoster({monday: snapshot.start, revision: snapshot.roster_revision, moves, also});
      dialog.close();
    } catch (error) {
      inputs.forEach(el => { el.disabled = false; });
      save.disabled = cancel.disabled = false;
      status.textContent = error.message;
    }
  };
  recount();
  dialog.showModal();
}

function renderTeams(root) {
  const summary = data.team_summary;
  get("team-tools").hidden = !summary;
  if (!summary) {
    root.textContent = data.team_issue || "Немає даних про команди.";
    return;
  }
  const select = get("team-filter");
  const edit = get("edit-teams");
  edit.hidden = !data.can_edit_teams;
  edit.onclick = data.can_edit_teams ? () => editTeams(data) : null;
  const groups = [...summary.teams, summary.outside];
  if (select.options.length === 1) {
    groups.forEach(g => select.add(new Option(teamTitle(g), g.name)));
  }
  root.innerHTML = teamReport(summary, data.start, view === "week", select.value);
}

function render() {
  if (!data || dataFor !== view) return;
  let now = data.now + (data.demo ? 0 : Math.min(30, (performance.now()-fetchedAt)/1000));
  const groups = new Map();
  for (const row of data.rows) {
    if (!groups.has(row.day)) groups.set(row.day, []);
    groups.get(row.day).push(row);
  }
  const root = get("report");
  const open = [...root.querySelectorAll("details.day[open]")].map(d => d.dataset.day);
  const offsets = new Map([...root.querySelectorAll(".task-strip")].map(el => [el.dataset.person, el.scrollLeft]));
  const expanded = new Set([...root.querySelectorAll(".public-goals[open]")].map(el => el.dataset.person));
  const focusedGoal = document.activeElement?.closest(".public-goals")?.dataset.person;
  const focused = document.activeElement?.closest(".task-strip button");
  const label = dateLabel.format(utcDay(data.start));
  get("caption").textContent = view === "month" ? monthLabel.format(utcDay(data.start)) : label;
  const incomplete = !data.history_available;
  get("warning").hidden = !incomplete;
  get("warning").textContent = "Історія ще не синхронізована або застаріла.";
  get("connection").textContent = data.demo ? "Демонстраційні дані" : `Синхронізовано о ${hhmm(data.now)}`;
  if (view === "week") {
    const range = new Intl.DateTimeFormat("uk-UA", {day:"numeric",month:"long",year:"numeric",timeZone:"UTC"});
    get("caption").textContent = range.formatRange(utcDay(data.start), new Date(utcDay(data.end) - 86400000));
  }
  get("processes").hidden = !data.can_view_goals || (data.demo && !data.local_preview);
  if (teamsMode) return renderTeams(root);
  const days = [...groups.keys()].sort().reverse();
  get("goals-toggle").hidden = !isDaily();
  get("goals-toggle").setAttribute("aria-pressed", String(goalsVisible));
  if (isDaily()) {
    const todayView = view === "day";
    const dailyRows = groups.get(data.start) || [];
    const live = [...new Map(dailyRows.filter(row => row.state === "open").map(row => [row.person,row])).values()];
    const awaiting = live.filter(row => row.pending_end != null).length;
    const paused = live.filter(row => row.pending_end == null && row.open_break !== null).length;
    const heading = todayView ? "Сьогодні" : "Вчора";
    const status = todayView ? `<span class="subtitle">Працюють: ${live.length-paused-awaiting} · На перерві: ${paused}${awaiting ? " · Очікують звіту: " + awaiting : ""}</span>` : "";
    const empty = todayView ? "Сьогодні ще немає записаних змін." : "За вчора змін не записано.";
    const goalStatus = goalsVisible && !data.goals_available
      ? '<p class="message" role="status">Цілі ще не синхронізовано.</p>' : "";
    root.innerHTML = `<section class="day"><div class="day-head"><h2>${heading}</h2>${status}</div>${goalStatus}` +
      (dailyRows.length ? timeline(dailyRows,data.start,now) : `<p class="message">${empty}</p>`) + "</section>";
    root.querySelectorAll(".task-strip").forEach(strip => {
      if (strip.matches(".public-goals")) {
        strip.open = expanded.has(strip.dataset.person);
        if (focusedGoal === strip.dataset.person) strip.querySelector("summary").focus({preventScroll:true});
      }
      strip.scrollLeft = offsets.get(strip.dataset.person) || 0;
      if (focused) [...strip.querySelectorAll("button")].find(b => b.dataset.shift === focused.dataset.shift &&
        b.dataset.goal === focused.dataset.goal)?.focus({preventScroll:true});
    });
    return;
  }
  get("report").innerHTML = totals(data.rows, now, view === "week" ? "Підсумок тижня · понеділок–неділя" : "Підсумок місяця") +
    days.map(day => `<details class="day" data-day="${day}"${open.includes(day) ? " open" : ""}><summary>${dateLabel.format(utcDay(day))} · ${groups.get(day).length} змін</summary>${timeline(groups.get(day),day,now)}</details>`).join("");
}

async function persistRoster(change) {
  let response;
  try {
    response = await fetch("/api/team-changes", {
      method: "POST", headers: {"Content-Type":"application/json", "X-RAHUY-Edit":"teams"},
      body: JSON.stringify(change)
    });
  } catch {
    throw new Error("Зв’язок перервано. Оновіть сторінку для перевірки складу.");
  }
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    throw new Error(result.error || "Не вдалося зберегти зміни. Перевірте доступ керівника.");
  }
  get("team-filter").value = "";
  reloadReport();
}

async function load() {
  const id = ++generation;
  const params = new URLSearchParams({view});
  if (teamsMode) params.set("teams", "1");
  if (isDaily() && goalsVisible && !teamsMode) params.set("goals", "1");
  if (view === "week" && get("week-date").value) params.set("date", get("week-date").value);
  if (view === "month" && get("month").value) params.set("date", get("month").value + "-01");
  try {
    const response = await fetch("/api/shifts?" + params, {cache:"no-store"});
    if (id !== generation) return;
    if (response.status === 401) {
      document.querySelector("dialog[open]")?.close();
      get("login").hidden = false; get("dashboard").hidden = true; get("logout").hidden = true; return;
    }
    if (!response.ok) throw new Error("request failed");
    const payload = await response.json();
    if (id !== generation) return;
    if (!payload.can_view_goals) document.querySelector("dialog[open]")?.close();
    data = payload; dataFor = view; fetchedAt = performance.now();
    get("login").hidden = true; get("dashboard").hidden = false; get("logout").hidden = data.demo;
    get("month").max = data.today.slice(0,7);
    get("month").value ||= get("month").max;
    get("week-date").max = data.today;
    if (view === "week") get("week-date").value ||= data.start;
    render();
  } catch {
    if (id === generation) get("connection").textContent = "Немає зв’язку з дашбордом";
  }
}

function reloadReport() {
  dataFor = null;
  get("team-tools").hidden = true;
  get("report").textContent = "";
  get("week-picker").hidden = view !== "week";
  load();
}
document.querySelectorAll("[data-mode]").forEach(button => button.addEventListener("click", () => {
  if (button.getAttribute("aria-pressed") === "true") return;
  teamsMode = button.dataset.mode === "teams";
  document.querySelectorAll("[data-mode]").forEach(b => b.setAttribute("aria-pressed", String(b === button)));
  document.querySelector(".controls").hidden = teamsMode;
  reloadReport();
}));
get("team-filter").addEventListener("change", render);
get("week-date").addEventListener("change", reloadReport);
tabs.forEach(button => button.addEventListener("click", () => {
  if (view === button.dataset.view) return;
  view = button.dataset.view;
  tabs.forEach(b => b.setAttribute("aria-pressed", String(b === button)));
  get("archive").hidden = view !== "month"; get("now-key").hidden = view !== "day";
  get("goals-toggle").hidden = !isDaily();
  reloadReport();
}));
get("month").addEventListener("change", reloadReport);
get("sort").addEventListener("change", render);
get("goals-toggle").addEventListener("click", () => {
  goalsVisible = !goalsVisible;
  get("goals-toggle").setAttribute("aria-pressed", String(goalsVisible));
  if (goalsVisible) load();
  else render();
});
get("logout").addEventListener("click", async () => {
  const response = await fetch("/logout", {method:"POST"});
  if (response.ok) location.reload();
});

async function start() {
  if (location.protocol === "file:") {
    get("local-file").hidden = false;
    return;
  }
  const fragment = location.hash.slice(1);
  if (fragment) {
    const shared = fragment.startsWith("share=");
    const code = shared ? fragment.slice("share=".length) : fragment;
    history.replaceState(null,"",location.pathname);
    try {
      const response = await fetch(shared ? "/share-login" : "/login", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({code})});
      if (!response.ok) get("login-message").textContent = shared
        ? "Це посилання більше не діє. Відкрийте актуальну кнопку в гілці «БОТ»."
        : "Посилання вже використано або термін його дії минув. Увійдіть знову через Telegram.";
    } catch { get("login-message").textContent = "Не вдалося перевірити посилання. Спробуйте відкрити його ще раз."; }
  }
  await load();
  setInterval(() => { if (!document.hidden && view === "day" && !get("dashboard").hidden) load(); }, 12000);
  setInterval(() => { if (!document.hidden && !teamsMode && view === "day" && !get("dashboard").hidden) render(); }, 2000);
}
document.addEventListener("DOMContentLoaded", start);
