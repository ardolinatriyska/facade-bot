/* Lucide icons
ISC License

Copyright (c) 2026 Lucide Icons and Contributors

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

---

The following Lucide icons are derived from the Feather project:

airplay, alert-circle, alert-octagon, alert-triangle, aperture, arrow-down-circle, arrow-down-left, arrow-down-right, arrow-down, arrow-left-circle, arrow-left, arrow-right-circle, arrow-right, arrow-up-circle, arrow-up-left, arrow-up-right, arrow-up, at-sign, calendar, cast, check, chevron-down, chevron-left, chevron-right, chevron-up, chevrons-down, chevrons-left, chevrons-right, chevrons-up, circle, clipboard, clock, code, columns, command, compass, corner-down-left, corner-down-right, corner-left-down, corner-left-up, corner-right-down, corner-right-up, corner-up-left, corner-up-right, crosshair, database, divide-circle, divide-square, dollar-sign, download, external-link, feather, frown, hash, headphones, help-circle, info, italic, key, layout, life-buoy, link-2, link, loader, lock, log-in, log-out, maximize, meh, minimize, minimize-2, minus-circle, minus-square, minus, monitor, moon, more-horizontal, more-vertical, move, music, navigation-2, navigation, octagon, pause-circle, percent, plus-circle, plus-square, plus, power, radio, rss, search, server, share, shopping-bag, sidebar, smartphone, smile, square, table-2, tablet, target, terminal, trash-2, trash, triangle, tv, type, upload, x-circle, x-octagon, x-square, x, zoom-in, zoom-out

The MIT License (MIT) (for the icons listed above)

Copyright (c) 2013-present Cole Bemis

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
*/
"use strict";
const taskIcons = {
  Camera: '<path d="M13.997 4a2 2 0 0 1 1.76 1.05l.486.9A2 2 0 0 0 18.003 7H20a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2h1.997a2 2 0 0 0 1.759-1.048l.489-.904A2 2 0 0 1 10.004 4z"/><circle cx="12" cy="13" r="3"/>',
  Check: '<path d="M20 6 9 17l-5-5"/>',
  Plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
  X: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
  Users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><path d="M16 3.128a4 4 0 0 1 0 7.744"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><circle cx="9" cy="7" r="4"/>',
  FileText: '<path d="M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706l3.588 3.588A2.4 2.4 0 0 1 20 8v12a2 2 0 0 1-2 2z"/><path d="M14 2v5a1 1 0 0 0 1 1h5"/><path d="M10 9H8"/><path d="M16 13H8"/><path d="M16 17H8"/>',
  Download: '<path d="M12 15V3"/><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/>',
};

const icon = key => `<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${taskIcons[key]}</svg>`;
const quantity = new Intl.NumberFormat("uk-UA", {maximumFractionDigits:3});
const plural = new Intl.PluralRules("uk-UA");
const unitLabel = (unit, n) => unit === "секції" ?
  ({one:"секція", few:"секції", many:"секцій", other:"секції"})[plural.select(n)] : unit;
const money = cents => cents == null ? "Не задано" : (cents / 100).toLocaleString("uk-UA", {minimumFractionDigits:2}) + " грн";
const photoUrl = id => "/api/task-photos/" + encodeURIComponent(id);
const goalResultLabels = {done:"Виконано", partial:"Частково"};

function publicGoalTags(person) {
  const titles = [...new Set(person.shifts.flatMap(row => row.goal_titles || []))];
  if (!titles.length) return "";
  const items = titles.map(title => `<span class="goal-title" title="${escapeText(title)}">${escapeText(title)}</span>`).join("");
  return `<div class="task-strip goal-titles" role="region" aria-label="Цілі зміни" tabindex="0" data-person="${escapeText(person.shifts[0].person)}">${items}</div>`;
}

function shiftDetails(person) {
  const shifts = person.shifts.filter(row => row.details).sort((a,b) => a.start - b.start);
  if (!shifts.length) return '<div class="task-strip empty">Без даних про цілі</div>';
  const chips = shifts.map(row => {
    const {id, goals, report, photos} = row.details;
    const closed = row.state === "closed";
    const button = (key, type, title, text) => `<button type="button" class="task-chip ${type}" data-shift="${escapeText(id)}" data-goal="${escapeText(key)}" title="${escapeText(title)}" aria-label="${escapeText(title)}">${text}</button>`;
    const lines = goals.map((g,index) => {
      const saved = g.completion?.status;
      const counted = (closed || saved) && g.actual != null;
      const evidence = g.completion?.measurement;
      const value = evidence ? quantity.format(evidence.actual) : counted ? quantity.format(g.actual) + (g.plan == null ? "" : " / " + quantity.format(g.plan)) :
        g.plan == null ? "" : "План " + quantity.format(g.plan);
      const metric = value && value + " " + unitLabel(evidence?.unit ?? g.unit, evidence?.actual ?? g.plan ?? g.actual);
      const done = saved ? saved === "done" : counted && g.actual > 0 && (g.plan == null || g.actual >= g.plan);
      const photoCount = (g.images?.length || 0) + (g.completion?.photos.length || 0);
      const title = (g.shared ? "Спільна ціль: " : "") + g.title + (metric ? " · " + metric : "") +
        (saved ? " · " + goalResultLabels[saved] : closed && !counted ? " · Без обсягу" : "") + " · Фото: " + photoCount;
      return button(index, done ? "done" : counted || saved === "partial" ? "partial" : "", title,
        (g.shared ? icon("Users") : "") + (done ? icon("Check") : "") +
        `<span>${escapeText(g.title)}</span>${metric || saved === "partial" ? `<b>${escapeText(metric || goalResultLabels[saved])}</b>` : ""}<i>${icon("Camera")}${photoCount || ""}</i>`);
    });
    const answers = goals.some(goal => goal.answer && goal.answer.status !== "skipped");
    if (closed && (report || photos.length || answers)) {
      const label = report || (answers ? "Звіт за цілями" : "Фотозвіт");
      lines.push(button("report","result",label, icon("FileText") + `<span>${escapeText(label)}</span>`));
    } else if (closed) lines.push('<small>Звіт не подано</small>');
    if (!data.demo || data.local_preview) lines.push(button("new","new","Додати процес",icon("Plus") + (goals.length ? "" : "Процес")));
    return (shifts.length > 1 ? `<small>${hhmm(row.start)}</small>` : "") + lines.join("");
  });
  return `<div class="task-strip" data-person="${escapeText(shifts[0].person)}">${chips.join("")}</div>`;
}

async function taskRequest(url, body) {
  const options = {cache:"no-store", headers:{}};
  if (body) {
    options.method = "POST";
    options.headers["X-RAHUY-Edit"] = "tasks";
    if (body instanceof FormData) options.body = body;
    else {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
  }
  const result = await fetch(url, options);
  if (!result.ok) throw new Error(({
    400:"Перевірте файл або числові значення.",
    403:"Потрібен вхід керівника через Telegram.",
    404:"Зміна вже недоступна. Оновіть сторінку.",
    409:"Дані змінилися або запис уже існує. Перевірте задачу ще раз.",
    413:"Завелике фото. Виберіть менше зображення."
  })[result.status] || "Не вдалося зберегти. Перевірте з’єднання.");
  return result.json();
}

function taskDialog(title, caption, wide = false) {
  const dialog = document.createElement("dialog");
  dialog.className = "task-dialog" + (wide ? " price-list" : "");
  dialog.setAttribute("aria-label", title);
  dialog.innerHTML = `<div class="task-heading"><div><p>${escapeText(caption)}</p><h2>${escapeText(title)}</h2></div>
    <button type="button" aria-label="Закрити" title="Закрити">${icon("X")}</button></div>
    <div class="task-body">Завантаження…</div><p class="task-error" role="alert"></p>`;
  dialog.querySelector("button").onclick = () => dialog.close();
  dialog.onclose = () => dialog.remove();
  document.body.append(dialog);
  dialog.showModal();
  return dialog;
}

async function runTask(dialog, fn) {
  if (dialog.dataset.busy) return;
  const error = dialog.querySelector(".task-error");
  error.textContent = "";
  dialog.dataset.busy = "true";
  try { await fn(); }
  catch (e) { error.textContent = e.message; }
  finally { delete dialog.dataset.busy; }
}

function reportMarkup(detail) {
  const links = detail.photos.filter(url => /^https:\/\/t\.me\/c\/\d+\/\d+$/.test(url))
    .map((url, i) => `<a href="${escapeText(url)}" target="_blank" rel="noopener noreferrer">Фото зміни ${i+1}</a>`);
  const labels = {done:"Виконано", partial:"Частково", no:"Не виконано", skipped:"Без відповіді"};
  const answers = detail.goals.filter(goal => goal.answer).map(goal =>
    `<li><b>${escapeText(goal.original || goal.title)}</b><p>${escapeText(labels[goal.answer.status])}${goal.answer.note ? " · " + escapeText(goal.answer.note) : ""}</p></li>`);
  const text = detail.report ? `<p>${escapeText(detail.report)}</p>` : answers.length ? "" : "<p>Без текстового звіту</p>";
  return `<section class="task-result"><b>Фактично виконано за зміну</b>${text}${answers.length ? `<ul class="task-answers">${answers.join("")}</ul>` : ""}${links.join(" ")}</section>`;
}

function goalCompletionMarkup(goal) {
  const result = goal?.completion;
  if (!result) return "";
  const links = result.photos.filter(url => /^https:\/\/t\.me\/c\/\d+\/\d+$/.test(url)).map((url, i) =>
    `<a href="${escapeText(url)}" target="_blank" rel="noopener noreferrer">Фото цілі ${i+1} · Telegram</a>`);
  const label = goalResultLabels[result.status];
  const measure = result.measurement || goal;
  const actual = measure.actual == null ? "" : ` · ${quantity.format(measure.actual)} ${unitLabel(measure.unit, measure.actual)}`;
  const summary = label ? `<p>${escapeText(label + actual)}</p>` : "";
  return `<section class="task-result"><b>Виконання цілі</b>${summary}${links.join(" ")}</section>`;
}

function bindPhotoUpload(dialog, detail, goal) {
  const input = dialog.querySelector('[type="file"]');
  const gallery = dialog.querySelector(".task-gallery");
  const images = new Set(goal.images);
  function renderPhotos() {
    gallery.innerHTML = [...images].map(id => `<a href="${photoUrl(id)}" target="_blank" rel="noopener"><img src="${photoUrl(id)}" alt="Фото задачі"></a>`).join("");
    dialog.querySelector(".task-count").textContent = `${images.size} / 12`;
    input.disabled = images.size >= 12;
  }
  renderPhotos();
  input.onchange = () => runTask(dialog, async () => {
    const files = [...input.files];
    input.value = "";
    if (files.length + images.size > 12) throw new Error("До однієї задачі можна додати 12 фото.");
    try {
      for (const file of files) {
        if (file.size > 11*1024*1024) throw new Error("Максимальний розмір фото 11 МБ.");
        const form = new FormData();
        form.append("shift", detail.id);
        form.append("goal", goal.goal_id);
        form.append("photo", file);
        const result = await taskRequest("/api/task-photos", form);
        images.add(result.photo_id);
        renderPhotos();
      }
    } finally { await load(); }
  });
}

function openTask(row, key) {
  const detail = row.details;
  const report = key === "report";
  const goal = detail.goals[Number(key)];
  const closed = row.state === "closed";
  const dialog = taskDialog(report ? "Звіт за зміну" : goal?.title || "Нова ціль", row.name + " · " + row.capture);
  const body = dialog.querySelector(".task-body");
  if (report || (data.demo && !data.local_preview)) {
    body.innerHTML = reportMarkup(detail);
    return;
  }
  const completion = goalCompletionMarkup(goal);
  body.innerHTML = completion;
  runTask(dialog, async () => {
    const catalog = await taskRequest("/api/processes");
    const options = catalog.items.filter(p => !goal?.unit || (goal.plan == null && goal.actual == null) || goal.unit === p.unit)
      .map(p => `<option value="${p.code}" ${goal?.code === p.code ? "selected" : ""}>${escapeText(p.category + " · " + p.title)}</option>`);
    const field = (name,label,value) => `<label>${label}<input name="${name}" inputmode="decimal" pattern="[0-9]{1,7}([.,][0-9]{1,3})?" placeholder="Не задано" value="${escapeText(value)}" ${value == null ? "" : "readonly"}></label>`;
    body.innerHTML = `${completion}${goal?.original && goal.original !== goal.title ? `<p class="task-original">${escapeText(goal.original)}</p>` : ""}
      ${goal?.shared ? `<p class="task-shared">${icon("Users")} Спільна ціль · один обсяг на всіх</p>` : ""}
      <form><label>Процес<select name="process" required ${goal?.code ? "disabled" : ""}>
      <option value="">Оберіть процес</option>${options.join("")}</select></label>
      <div class="task-values">${field("plan","План",goal?.plan)}${closed ? field("actual","Факт",goal?.actual) : ""}
      <label>Од.<output class="task-unit"></output></label></div>
      <div class="task-cost"></div>
      ${goal ? `<div class="task-upload"><button type="button">${icon("Camera")} Додати фото</button>
        <input type="file" multiple accept="image/jpeg,image/png,image/webp" hidden><small class="task-count"></small></div>
        <div class="task-gallery"></div>` : ""}
      ${closed ? reportMarkup(detail) : ""}
      <div class="task-foot"><button class="primary">${goal ? "Зберегти" : "Додати процес"}</button></div></form>`;
    if (goal) {
      body.querySelector(".task-upload button").onclick = () => body.querySelector('[type="file"]').click();
      bindPhotoUpload(dialog, detail, goal);
    }
    const form = body.querySelector("form");
    const fields = form.elements;
    const price = () => goal?.price ?? catalog.rates[fields.process.value] ?? null;
    function updatePrice() {
      const selected = catalog.items.find(p => p.code === fields.process.value);
      body.querySelector(".task-unit").textContent = selected?.unit || "—";
      const actual = fields.actual?.value.trim().replace(",",".");
      const rate = price();
      const amount = actual && rate != null && fields.actual.validity.valid
        ? money(Number((BigInt(Math.round(Number(actual)*1000))*BigInt(rate)+500n)/1000n)) : "—";
      body.querySelector(".task-cost").innerHTML = `<span>Тариф: ${money(rate)}</span><b>За фактом: ${amount}</b>`;
    }
    form.oninput = updatePrice;
    updatePrice();
    form.onsubmit = event => {
      event.preventDefault();
      runTask(dialog, async () => {
        const result = await taskRequest("/api/tasks", {shift:detail.id,goal:goal?.goal_id ?? null,code:fields.process.value,
          revision:goal?.revision ?? 0,plan:fields.plan.value,actual:fields.actual?.value || "",price:price()});
        await load();
        dialog.close();
        if (!goal) {
          const updated = data.rows.find(r => r.details?.id === detail.id);
          const index = updated?.details.goals.findIndex(g => g.goal_id === result.goal);
          if (index >= 0) openTask(updated,String(index));
        }
      });
    };
  });
}

get("report").addEventListener("click", event => {
  const button = event.target.closest(".task-chip");
  if (!button || !data?.can_view_goals) return;
  const row = data.rows.find(r => r.details?.id === button.dataset.shift);
  if (row) openTask(row,button.dataset.goal);
});

// Shared shift goals appear under each participant, but are one production record.
function dailyProduction(rows) {
  const unique = new Map();
  for (const row of rows) {
    for (const task of row.details?.goals || []) {
      const seen = unique.get(task.goal_id);
      if (!seen || row.state === "closed") unique.set(task.goal_id,{task,closed:row.state === "closed"});
    }
  }
  const groups = new Map();
  let unassigned = 0;
  for (const {task,closed} of unique.values()) {
    if (!task.code) { unassigned++; continue; }
    if (!groups.has(task.code)) groups.set(task.code, {task, count:0, plan:null, actual:null, amount:null, unpriced:false});
    const group = groups.get(task.code);
    group.count++;
    if (task.plan != null) group.plan += Math.round(task.plan*1000);
    if (closed && task.actual != null) {
      group.actual += Math.round(task.actual*1000);
      if (task.amount != null) group.amount += task.amount;
      else group.unpriced = true;
    }
  }
  const volume = (v,unit) => v == null ? "—" : quantity.format(v/1000) + " " + escapeText(unitLabel(unit,v/1000));
  const lines = [...groups.values()].map(({task,count,plan,actual,amount,unpriced}) => `<tr>
    <td>${escapeText(task.title)} <small>${escapeText(task.code)}</small></td>
    <td>${count}</td><td>${volume(plan,task.unit)}</td><td>${volume(actual,task.unit)}</td>
    <td>${amount == null || unpriced ? "—" : money(amount)}</td></tr>`);
  return `<div class="production-scroll"><table><thead><tr><th>Робота</th><th>Цілей</th><th>План</th><th>Факт</th><th>Сума</th></tr></thead>
    <tbody>${lines.join("")}</tbody></table></div><p class="subtitle">Цілей: ${unique.size} · Без прив’язки до процесу: ${unassigned}</p>`;
}

get("processes").onclick = () => {
  const dialog = taskDialog("Процеси й тарифи","Well Place 2 · " + dateLabel.format(utcDay(data.start)),true);
  runTask(dialog, async () => {
    const catalog = await taskRequest("/api/processes");
    const body = dialog.querySelector(".task-body");
    const head = ["Код","Процес","Етап","Робота","Од.","грн / од."];
    const values = p => [p.code,p.category,p.stage,p.title,p.unit];
    body.innerHTML = `<form><div class="task-search"><input type="search" aria-label="Пошук процесів" placeholder="Знайти роботу або код">
      <button type="button" id="task-export">${icon("Download")} CSV</button></div>
      <div class="task-table"><table><thead><tr>${head.map(s=>`<th>${s}</th>`).join("")}</tr></thead>
      <tbody>${catalog.items.map(p => `<tr>${values(p).map(v=>`<td>${escapeText(v)}</td>`).join("")}
        <td><input name="${p.code}" aria-label="Тариф: ${escapeText(p.title)}" inputmode="decimal" pattern="[0-9]{1,7}([.,][0-9]{1,2})?"
        value="${catalog.rates[p.code] == null ? "" : (catalog.rates[p.code]/100).toFixed(2).replace(".",",")}" placeholder="—"></td></tr>`).join("")}
      </tbody></table></div><div class="task-foot"><span>${catalog.items.length} позиції</span><button class="primary">Зберегти тарифи</button></div></form>`;
    const form = body.querySelector("form");
    if (data.goals_available && goalsVisible && isDaily()) {
      const switcher = document.createElement("nav");
      switcher.setAttribute("aria-label", "Процеси");
      switcher.innerHTML = '<button aria-pressed="true">Тарифи</button><button aria-pressed="false">Облік за день</button>';
      const production = document.createElement("section");
      production.innerHTML = dailyProduction(data.rows);
      production.hidden = true;
      body.prepend(switcher);
      body.append(production);
      [...switcher.children].forEach((button,index) => {
        button.onclick = () => {
          form.hidden = index === 1;
          production.hidden = !form.hidden;
          for (const b of switcher.children) b.setAttribute("aria-pressed", String(b === button));
        };
      });
    }
    const search = form.querySelector('[type="search"]');
    search.oninput = () => form.querySelectorAll("tbody tr").forEach(tr => {
      tr.hidden = !tr.textContent.toLowerCase().includes(search.value.trim().toLowerCase());
    });
    form.addEventListener("invalid", () => { search.value = ""; search.oninput(); }, true);
    get("task-export").onclick = () => {
      if (!form.reportValidity()) return;
      const lines = [head,...catalog.items.map(p => [...values(p),form.elements[p.code].value])];
      const csv = lines.map(line => line.map(v=>'"'+v.replaceAll('"','""')+'"').join(";")).join("\r\n");
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob(["\uFEFF",csv],{type:"text/csv;charset=utf-8"}));
      link.download = "rahuy-processes.csv";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href),1000);
    };
    form.onsubmit = event => {
      event.preventDefault();
      runTask(dialog,async () => {
        const rates = {};
        for (const p of catalog.items) {
          const field = form.elements[p.code];
          if (field.value !== field.defaultValue) rates[p.code] = field.value;
        }
        if (Object.keys(rates).length) await taskRequest("/api/processes",{rates,revision:catalog.revision});
        dialog.close();
      });
    };
  });
};
