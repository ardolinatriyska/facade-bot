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
let goalsVisible = false;
const isDaily = () => view === "day" || view === "yesterday";

function until(row, now) {
  return Math.max(row.start ?? 0, row.end ?? (row.state === "stale" ? row.seen : now));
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

function goalProgress(goal, row) {
  const unit = goal.unit ? ` ${goal.unit}` : "";
  const plan = goal.plan === null ? "" : `${goalNumber.format(goal.plan)}${unit}`;
  if (row.state === "open") return plan ? `План: ${plan} · У роботі` : "У роботі";
  if (row.state === "stale") return plan ? `План: ${plan} · Немає зв’язку` : "Немає зв’язку";
  if (goal.actual === null && plan) return `План: ${plan} · Факт не вказано`;
  if (goal.actual === null) return "Без числового плану";
  const actual = `${goalNumber.format(goal.actual)}${unit}`;
  return plan && goal.percentage !== null ? `${goalNumber.format(goal.actual)} із ${plan} · ${goalNumber.format(goal.percentage)}%` : actual;
}

function shiftDetails(person, open) {
  return person.shifts.filter(row => row.details).sort((a,b) => (a.start ?? 0) - (b.start ?? 0)).map(row => {
    const {id, goals, report, photos} = row.details;
    const primary = goals[0];
    const capture = person.shifts.length > 1 && row.capture ? `${row.capture} · ` : "";
    const caption = primary ? `${capture}Ціль: ${primary.title}` : `${capture}Звіт за зміну`;
    const progress = primary ? goalProgress(primary, row) : "Ціль не задано";
    const more = goals.length > 1 ? ` · Ще ${goals.length - 1}` : "";
    const goalList = goals.slice(1).map(goal => `<li>${escapeText(goal.title)} <span>${escapeText(goalProgress(goal,row))}</span></li>`).join("");
    const links = photos.filter(url => /^https:\/\/t\.me\/c\/\d+\/\d+$/.test(url)).map((url, i) =>
      `<a href="${escapeText(url)}" target="_blank" rel="noopener noreferrer">Фото ${i + 1}</a>`).join("");
    const result = report ? `<p class="shift-result"><strong>Що зроблено:</strong> ${escapeText(report)}</p>` : "";
    const summary = `<span class="goal-caption">${escapeText(caption)}</span>` +
      `<span class="goal-progress">${escapeText(progress + more)}</span>`;
    if (!goalList && !result && !links) return `<p class="shift-details goal-line">${summary}</p>`;
    return `<details class="shift-details" data-shift="${escapeText(id)}"${open.has(id) ? " open" : ""}>` +
      `<summary>${summary}</summary>` +
      `<div class="goal-body">${goalList ? `<ul>${goalList}</ul>` : ""}${result}` +
      `${links ? `<p class="goal-photos">${links}</p>` : ""}</div></details>`;
  }).join("");
}

function allocationNote(person, captures = null) {
  if (!person.general && !captures) return "";
  const portion = seconds => `<b>${span(seconds)}</b>` +
    (person.duty ? ` · ${goalNumber.format(Math.round(1000 * seconds / person.work) / 10)}%` : "");
  const regular = captures ? [...captures].map(([name, seconds]) =>
    `<span>${escapeText(name)}: ${portion(seconds)}</span>`).join("") :
    `<span>На захватці: ${portion(person.work-person.general)}</span>`;
  return `<div class="allocation-note">${regular}` +
    (person.duty ? `<span class="duty-label">Бригадир: ${portion(person.duty)}</span>` : "") +
    (person.general > person.duty ? `<span class="general-label">Загальні роботи: ${portion(person.general-person.duty)}</span>` : "") +
    "</div>";
}

function timeline(rows, day, now, openGoals = new Set()) {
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
        const general = workWindows(row, now);
        const duty = workWindows(row, now, true);
        if (split && !row.capture_spans && row.capture && worked(row, now) > windowTime(row, now)) {
          credit(row.capture, worked(row, now) - windowTime(row, now));
        }
        if (row.capture_spans && row.end != null) {
          for (const [name,,,seconds] of row.capture_spans) credit(name, seconds);
        }
        const addRegular = (a,b,kind) => {
          if (!row.capture_spans) return add(a,b,kind,row.capture);
          for (const [name,start,end] of row.capture_spans) {
            const x = Math.max(start,a), y = Math.min(end ?? b,b);
            if (y <= x) continue;
            add(x,y,kind,name);
            if (row.end == null) credit(name, y-x);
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
      const state = active ? active.open_break !== null ? "На перерві" : active.foreman_work_start != null ? "Бригадир" : switching ? "На загальних роботах" : "На зміні"
        : person.shifts.some(row => row.state === "stale") ? "Немає зв’язку" : "Завершено";
      const captures = switching ? "Загальні роботи" : split ? active?.capture :
        [...new Set(person.shifts.map(row => row.capture).filter(Boolean))].join(", ");
      const tags = {work:"Робота",pause:"Перерва",unknown:"Без деталізації",general:"Загальні роботи",
                    duty:"Бригадирська робота", "general-unknown":"Загальні роботи · без деталізації"};
      const label = (a,b,k,capture) => `${tags[k]}${capture ? ` · ${capture}` : ""}: ${hhmm(a)}–${hhmm(b)}`;
      const intervals = segments.map(([a,b,k,capture]) => label(a,b,k,capture)).join("; ");
      const description = [roleLabels.get(person.role), intervals || "Години без часу початку й кінця"].filter(Boolean).join(". ");
      const track = segments.map(([a,b,k,capture]) => `<span class="segment ${k}" style="left:${point(a)}%;width:${point(b)-point(a)}%" title="${escapeText(label(a,b,k,capture))}"></span>`).join("");
      const line = day === data.today && now > lower && now < upper ? `<span class="current" style="left:${point(now)}%"></span>` : "";
      const details = isDaily() && goalsVisible && data.can_view_goals ? shiftDetails(person, openGoals) : "";
      return `<div class="name">${name}<small>${state}${captures ? " · " + escapeText(captures) : ""}</small></div><div class="track" role="img" aria-label="${escapeText(description)}">${track}${line}</div><span class="number">${span(person.work)}</span>${allocationNote(person, byCapture)}${details}`;
    });
}

function totals(rows, now, title) {
  const people = groupPeople(rows.filter(row => row.state === "closed"), now);
  if (!people.length) return `<p class="message">За цей період ще немає завершених змін.</p>`;
  const maximum = people.reduce((max, person) => Math.max(max, person.work), 1);
  const summary = peopleRows(people, (a,b) => b.work-a.work, (person, name) => {
    const regular = person.work - person.general;
    const segment = (kind, label, seconds, offset) => seconds > 0
      ? `<span class="segment ${kind}" style="left:${100*offset/maximum}%;width:${100*seconds/maximum}%" title="${label}: ${span(seconds)}"></span>`
      : "";
    const track = segment("work", "На захватці", regular, 0) +
      segment("duty", "Бригадирська робота", person.duty, regular) +
      segment("general", "Загальні роботи", person.general-person.duty, regular+person.duty);
    return `<div class="name">${name}</div><div class="track">${track}</div><span class="number">${span(person.work)}</span>${allocationNote(person)}`;
  });
  return `<section class="summary"><h2>${title}</h2>${summary}</section>`;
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
  const openGoals = new Set([...root.querySelectorAll("details.shift-details[open]")].map(d => d.dataset.shift));
  const activeElement = document.activeElement;
  const goalFocus = activeElement?.closest("details.shift-details");
  const label = dateLabel.format(utcDay(data.start));
  get("caption").textContent = view === "month" ? monthLabel.format(utcDay(data.start)) : label;
  const incomplete = !data.history_available;
  get("warning").hidden = !incomplete;
  get("warning").textContent = "Історія ще не синхронізована або застаріла.";
  get("connection").textContent = data.demo ? "Демонстраційні дані" : `Синхронізовано о ${hhmm(data.now)}`;
  const days = [...groups.keys()].sort().reverse();
  get("goals-toggle").hidden = !isDaily() || !data.can_view_goals;
  get("goals-toggle").setAttribute("aria-pressed", String(goalsVisible));
  if (isDaily()) {
    const todayView = view === "day";
    const dailyRows = groups.get(data.start) || [];
    const live = [...new Map(dailyRows.filter(row => row.state === "open").map(row => [row.person,row])).values()];
    const paused = live.filter(row => row.open_break !== null).length;
    const heading = todayView ? "Сьогодні" : "Вчора";
    const status = todayView ? `<span class="subtitle">${live.length-paused} працюють · ${paused} на перерві</span>` : "";
    const empty = todayView ? "Сьогодні ще немає записаних змін." : "За вчора змін не записано.";
    const goalStatus = goalsVisible && data.can_view_goals && !data.goals_available
      ? '<p class="message" role="status">Цілі ще не синхронізовано.</p>' : "";
    root.innerHTML = `<section class="day"><div class="day-head"><h2>${heading}</h2>${status}</div>${goalStatus}` +
      (dailyRows.length ? timeline(dailyRows,data.start,now,openGoals) : `<p class="message">${empty}</p>`) + "</section>";
    if (goalFocus) {
      const same = [...root.querySelectorAll("details.shift-details")].find(d => d.dataset.shift === goalFocus.dataset.shift);
      (same && [...same.querySelectorAll("a")].find(a => a.href === activeElement.href) || same?.querySelector("summary"))
        ?.focus({preventScroll:true});
    }
    return;
  }
  get("report").innerHTML = totals(data.rows, now, view === "week" ? "Підсумок тижня · понеділок–неділя" : "Підсумок місяця") +
    days.map(day => `<details class="day" data-day="${day}"${open.includes(day) ? " open" : ""}><summary>${dateLabel.format(utcDay(day))} · ${groups.get(day).length} змін</summary>${timeline(groups.get(day),day,now)}</details>`).join("");
}

async function load() {
  const id = ++generation;
  const params = new URLSearchParams({view});
  if (isDaily() && goalsVisible) params.set("goals", "1");
  if (view === "month" && get("month").value) params.set("date", get("month").value + "-01");
  try {
    const response = await fetch("/api/shifts?" + params, {cache:"no-store"});
    if (id !== generation) return;
    if (response.status === 401) {
      get("login").hidden = false; get("dashboard").hidden = true; get("logout").hidden = true; return;
    }
    if (!response.ok) throw new Error("request failed");
    const payload = await response.json();
    if (id !== generation) return;
    data = payload; dataFor = view; fetchedAt = performance.now();
    get("login").hidden = true; get("dashboard").hidden = false; get("logout").hidden = data.demo;
    get("month").max = data.today.slice(0,7);
    get("month").value ||= get("month").max;
    render();
  } catch {
    if (id === generation) get("connection").textContent = "Немає зв’язку з дашбордом";
  }
}

tabs.forEach(button => button.addEventListener("click", () => {
  if (view === button.dataset.view) return;
  view = button.dataset.view;
  tabs.forEach(b => b.setAttribute("aria-pressed", String(b === button)));
  get("archive").hidden = view !== "month"; get("now-key").hidden = view !== "day";
  get("goals-toggle").hidden = !isDaily() || !data?.can_view_goals;
  get("report").textContent = "";
  load();
}));
get("month").addEventListener("change", load);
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
  setInterval(() => { if (!document.hidden && view === "day" && !get("dashboard").hidden) render(); }, 2000);
}
start();
