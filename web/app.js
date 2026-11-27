/* Delhi Bus Crowding Planner — front end (vanilla JS + Leaflet). */
const COLORS = { seats: "#15803d", standing: "#c27803", crowded: "#c81e1e", null: "#98a2b3" };
const LABEL = { seats: "Seats available", standing: "Standing room", crowded: "Crowded" };
const $ = (s) => document.querySelector(s);
const fmtMin = (s) => Math.round(s / 60);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const pill = (lvl, text) => `<span class="pill ${lvl || "nodata"}">${esc(text || LABEL[lvl] || "No data")}</span>`;
const confText = { high: "high confidence", medium: "medium confidence", low: "low confidence — few tickets here" };

function tiles(map) {
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors', maxZoom: 19,
    className: "muted-tiles",
  }).addTo(map);
}

/* ------------------------------------------------------------------ tabs */
document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((x) => x.classList.toggle("active", x === b));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === b.dataset.tab));
  if (b.dataset.tab === "ops") { initOps(); setTimeout(() => opsMap.invalidateSize(), 50); }
  if (b.dataset.tab === "plan") setTimeout(() => map.invalidateSize(), 50);
}));

/* ------------------------------------------------------------------ commuter map */
const map = L.map("map", { preferCanvas: true }).setView([28.63, 77.22], 11);
tiles(map);
const planLayer = L.layerGroup().addTo(map);
let pickNext = "from";
map.on("click", (e) => {
  const v = `${e.latlng.lat.toFixed(5)},${e.latlng.lng.toFixed(5)}`;
  $("#" + pickNext).value = v;
  pickNext = pickNext === "from" ? "to" : "from";
});

/* autocomplete on stop names */
function autocomplete(input) {
  const box = document.createElement("div"); box.className = "sugg"; box.hidden = true;
  document.body.appendChild(box);
  let timer;
  input.addEventListener("input", () => {
    clearTimeout(timer);
    const q = input.value.trim();
    if (q.length < 2 || /^-?\d/.test(q)) { box.hidden = true; return; }
    timer = setTimeout(async () => {
      const res = await fetch(`/api/places?q=${encodeURIComponent(q)}`).then((r) => r.json());
      // only show suggestions while the user is still typing in this box
      if (document.activeElement !== input || input.value.trim() !== q) return;
      const r = input.getBoundingClientRect();
      Object.assign(box.style, { left: r.left + "px", top: r.bottom + window.scrollY + "px", width: r.width + "px" });
      box.innerHTML = res.map((p) => `<div data-v="${esc(p.name)}">${esc(p.name)}</div>`).join("");
      box.hidden = !res.length;
    }, 200);
  });
  box.addEventListener("mousedown", (e) => { if (e.target.dataset.v) { input.value = e.target.dataset.v; box.hidden = true; } });
  input.addEventListener("blur", () => setTimeout(() => (box.hidden = true), 150));
}
autocomplete($("#from")); autocomplete($("#to"));

let lastResult = null;
$("#planForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const params = new URLSearchParams({
    from: $("#from").value, to: $("#to").value,
    depart: `${$("#date").value}T${$("#time").value}`, comfort: $("#comfort").value,
  });
  document.querySelectorAll(".sugg").forEach((b) => (b.hidden = true));
  $("#results").innerHTML = `<div class="spinner">Finding buses…</div>`;
  try {
    const r = await fetch(`/api/journeys?${params}`);
    if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
    lastResult = await r.json();
    renderResults(lastResult);
  } catch (err) {
    $("#results").innerHTML = `<div class="err">${esc(err.message)}</div>`;
  }
});
$("#comfort").addEventListener("change", () => { if (lastResult) $("#planForm").requestSubmit(); });

function strip(segs) {
  const tot = segs.reduce((a, s) => a + s.tt_s, 0) || 1;
  return `<div class="strip" title="Crowding along the ride">${segs.map((s) =>
    `<span style="width:${(100 * s.tt_s) / tot}%;background:${COLORS[s.level]}"></span>`).join("")}</div>`;
}

function renderResults(res) {
  const dayName = { weekday: "weekday", saturday: "Saturday", sunday: "Sunday / holiday" }[res.daytype];
  if (!res.options.length) {
    $("#results").innerHTML = `<div class="err">No bus option found within walking distance. Try nearby stops.</div>`;
    return;
  }
  $("#results").innerHTML = `<p class="note">${esc(res.from.name)} → ${esc(res.to.name)} · ${dayName}</p>` +
    res.options.map((o, i) => {
      const bus = o.legs.filter((l) => l.type === "bus");
      const better = (o.later || []).find((x) => rank(x.worst_level) < rank(o.crowding));
      return `<div class="card" data-i="${i}">
        <div>${o.tags.map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</div>
        <div class="top"><span class="mins">${o.total_min} min</span>${pill(o.crowding)}</div>
        <div class="meta">${o.depart} → ${o.arrive} · ${o.transfers ? o.transfers + " change" : "direct"} · ${o.walk_min} min walk</div>
        <div class="chips">${bus.map((l) => `<span class="chip">${esc(l.route)}</span>`).join("<span>›</span>")}</div>
        ${bus.map((l) => strip(l.crowding.segments)).join("")}
        <div class="note">Crowding ${confText[o.confidence]}.
          ${o.quiet_hour ? `Same trip at a quiet hour (${String(o.quiet_hour.hour).padStart(2, "0")}:00): <b>${o.quiet_hour.total_min} min</b>.` : ""}</div>
        ${better ? `<div class="later">Leave at ${better.depart} (+${better.minutes_later} min) → <b>${esc(better.worst_label)}</b>, arrive ${better.arrive}</div>` : ""}
        <div class="legs">${o.legs.map(legHtml).join("")}</div>
      </div>`;
    }).join("");
  document.querySelectorAll(".card").forEach((c) => c.addEventListener("click", () => selectOption(+c.dataset.i)));
  selectOption(0);
}

const rank = (l) => ({ seats: 0, standing: 1, crowded: 2 }[l] ?? 1);

function legHtml(l) {
  if (l.type === "walk" && l.duration_s < 45) return "";
  if (l.type === "walk") return `<div class="leg">🚶 Walk ${fmtMin(l.duration_s)} min${l.to ? " to " + esc(l.to) : ""}${l.transfer ? " (change buses)" : ""}</div>`;
  const c = l.crowding;
  const load = c.peak_load != null ? ` · busiest stretch ≈ ${c.peak_load} on board (bus holds ${Math.round(c.capacity)})` : "";
  return `<div class="leg">🚌 <b>${esc(l.route)}</b> ${esc(l.route_desc)}<br>
    Board <b>${esc(l.from_stop)}</b> ~${l.board_time} (wait ≈ ${fmtMin(l.wait_s)} min, ${l.buses_per_hour.toFixed(1)} buses/h)<br>
    Get off <b>${esc(l.to_stop)}</b> ${l.alight_time} · ${l.n_stops} stops, ${fmtMin(l.ride_s)} min<br>
    ${pill(c.worst, c.worst_label)} <span class="hint">${load}</span></div>`;
}

function selectOption(i) {
  document.querySelectorAll(".card").forEach((c) => c.classList.toggle("sel", +c.dataset.i === i));
  const o = lastResult.options[i];
  planLayer.clearLayers();
  const pts = [];
  const from = [lastResult.from.lat, lastResult.from.lon], to = [lastResult.to.lat, lastResult.to.lon];
  L.circleMarker(from, { radius: 7, color: "#1c2430", fillColor: "#fff", fillOpacity: 1, weight: 3 }).addTo(planLayer).bindTooltip("Start");
  L.circleMarker(to, { radius: 7, color: "#1c2430", fillColor: "#1c2430", fillOpacity: 1 }).addTo(planLayer).bindTooltip("Destination");
  pts.push(from, to);
  let prevEnd = from;
  o.legs.forEach((l, k) => {
    if (l.type !== "bus") return;
    const geom = l.geometry.map(([x, y]) => [y, x]);
    if (!geom.length) return;
    L.polyline([prevEnd, geom[0]], { color: "#667085", dashArray: "4 6", weight: 3 }).addTo(planLayer);
    // colour each segment by crowding: split geometry evenly by segment travel time
    const segs = l.crowding.segments, n = geom.length;
    const tot = segs.reduce((a, s) => a + s.tt_s, 0) || 1;
    let acc = 0;
    segs.forEach((s) => {
      const a = Math.floor((acc / tot) * (n - 1)); acc += s.tt_s;
      const b = Math.max(a + 1, Math.ceil((acc / tot) * (n - 1)));
      L.polyline(geom.slice(a, b + 1), { color: COLORS[s.level], weight: 6, opacity: 0.9 })
        .bindTooltip(`${esc(l.route)} · ${s.time} · ${LABEL[s.level] || "No data"}${s.load != null ? ` (≈${Math.round(s.load)} on board)` : ""}`)
        .addTo(planLayer);
    });
    L.circleMarker(geom[0], { radius: 5, color: "#1f5fbf", fillOpacity: 1 }).bindTooltip(`Board ${esc(l.from_stop)}`).addTo(planLayer);
    L.circleMarker(geom[n - 1], { radius: 5, color: "#1f5fbf", fillOpacity: 1 }).bindTooltip(`Get off ${esc(l.to_stop)}`).addTo(planLayer);
    pts.push(...geom);
    prevEnd = geom[n - 1];
  });
  L.polyline([prevEnd, to], { color: "#667085", dashArray: "4 6", weight: 3 }).addTo(planLayer);
  map.fitBounds(L.latLngBounds(pts).pad(0.1));
}

/* ------------------------------------------------------------------ operator view */
let opsMap, opsLayer, opsInit = false;
function initOps() {
  if (opsInit) return;
  opsInit = true;
  opsMap = L.map("opsMap", { preferCanvas: true }).setView([28.63, 77.2], 11);
  tiles(opsMap);
  opsLayer = L.layerGroup().addTo(opsMap);
  const upd = () => { $("#opsHourLbl").textContent = `${String($("#opsHour").value).padStart(2, "0")}:00`; refreshOps(); };
  $("#opsHour").addEventListener("change", upd);
  $("#opsHour").addEventListener("input", () => ($("#opsHourLbl").textContent = `${String($("#opsHour").value).padStart(2, "0")}:00`));
  $("#opsDay").addEventListener("change", () => { refreshHourly(); upd(); });
  refreshHourly(); upd();
}

async function refreshHourly() {
  const d = await fetch(`/api/operator/hourly?daytype=${$("#opsDay").value}`).then((r) => r.json());
  const W = 560, H = 150, hrs = d.hours, n = hrs.length, bw = W / n;
  let svg = "";
  hrs.forEach((h, i) => {
    let y = H;
    ["seats", "standing", "crowded"].forEach((lvl) => {
      const v = d.share[lvl][i] * H;
      y -= v;
      svg += `<rect x="${i * bw + 1}" y="${y}" width="${bw - 2}" height="${v}" fill="${COLORS[lvl]}" opacity="0.85"><title>${h}:00 ${LABEL[lvl]} ${(d.share[lvl][i] * 100).toFixed(0)}%</title></rect>`;
    });
    if (h % 3 === 0) svg += `<text x="${i * bw + bw / 2}" y="${H + 14}" font-size="10" text-anchor="middle" fill="#667085">${h}</text>`;
  });
  $("#hourly").innerHTML = svg;
}

async function refreshOps() {
  const day = $("#opsDay").value, hour = $("#opsHour").value;
  const [top, net] = await Promise.all([
    fetch(`/api/operator/top?daytype=${day}&hour=${hour}&n=20`).then((r) => r.json()),
    fetch(`/api/operator/network?daytype=${day}&hour=${hour}`).then((r) => r.json()),
  ]);
  $("#opsTable").innerHTML = `<table><tr><th>Route</th><th>Busiest stretch</th><th class="num">Load / holds</th><th class="num">Buses/h</th><th class="num">Extra buses</th></tr>
    ${top.map((r) => `<tr class="click" data-r="${esc(r.route_id)}"><td><b>${esc(r.route)}</b><br><span class="hint">${esc(r.desc)}</span></td>
      <td>${esc(r.peak_from)} → ${esc(r.peak_to)}<br>${pill(r.level)} <span class="hint">${esc(r.confidence)} conf.</span></td>
      <td class="num" title="${r.capped ? "Estimate exceeds twice rated capacity; shown at the cap" : ""}">${r.peak_load}${r.capped ? "+" : ""} / ${r.capacity}</td><td class="num">${r.buses_per_hour}</td><td class="num"><b>${r.extra_buses}</b></td></tr>`).join("")}</table>`;
  document.querySelectorAll("#opsTable tr.click").forEach((tr) => tr.addEventListener("click", () => showHeat(tr.dataset.r)));
  opsLayer.clearLayers();
  net.slice().reverse().forEach((f) => {
    L.polyline(f.c.map(([x, y]) => [y, x]), { color: COLORS[f.l], weight: 1.5 + Math.min(f.b, 60) / 12, opacity: 0.85 })
      .bindTooltip(`${LABEL[f.l]} · ≈${f.x} on a typical bus · ${f.b} buses/h on ${f.nr} route${f.nr > 1 ? "s" : ""}`).addTo(opsLayer);
  });
}

async function showHeat(routeId) {
  const d = await fetch(`/api/route/${encodeURIComponent(routeId)}?daytype=${$("#opsDay").value}`).then((r) => r.json());
  const nS = d.stops.length - 1, nH = d.hours.length, cw = 12, ch = 16, padL = 34, padT = 4;
  const W = padL + nS * cw, H = padT + nH * ch + 6;
  $("#heat").innerHTML = `<h3>${esc(d.route)} — load by hour and stretch</h3>
    <p class="hint">${esc(d.desc)} · colour = crowding level · hover for stop names. Bus holds ${Math.round(d.capacity || 0)} (${Math.round(d.seats || 0)} seats).</p>
    <canvas width="${W}" height="${H}"></canvas><div id="heatTip" class="hint"></div>`;
  const cv = $("#heat canvas"), ctx = cv.getContext("2d");
  ctx.font = "10px system-ui"; ctx.fillStyle = "#667085";
  d.hours.forEach((h, i) => { ctx.fillText(`${h}:00`, 0, padT + i * ch + 11); });
  d.load.forEach((row, i) => row.forEach((v, j) => {
    const lvl = d.level[i][j];
    ctx.fillStyle = v == null ? "#f2f4f7" : COLORS[lvl];
    ctx.globalAlpha = v == null ? 1 : Math.min(1, 0.35 + v / (d.capacity * 1.3));
    ctx.fillRect(padL + j * cw, padT + i * ch, cw - 1, ch - 1);
  }));
  ctx.globalAlpha = 1;
  cv.onmousemove = (e) => {
    const r = cv.getBoundingClientRect(), sx = W / r.width;
    const j = Math.floor(((e.clientX - r.left) * sx - padL) / cw), i = Math.floor(((e.clientY - r.top) * sx - padT) / ch);
    if (j >= 0 && j < nS && i >= 0 && i < nH) {
      const v = d.load[i][j];
      $("#heatTip").textContent = `${d.hours[i]}:00 · ${d.stops[j].name} → ${d.stops[j + 1].name} · ${v == null ? "no data" : "≈" + Math.round(v) + " on board"}`;
    }
  };
  opsLayer.clearLayers();
  const hi = d.hours.indexOf(+$("#opsHour").value);
  d.segments.forEach((seg, j) => {
    if (!seg.length) return;
    const lvl = hi >= 0 ? d.level[hi][j] : null;
    L.polyline(seg.map(([x, y]) => [y, x]), { color: COLORS[lvl], weight: 6 })
      .bindTooltip(`${esc(d.stops[j].name)} → ${esc(d.stops[j + 1].name)}`).addTo(opsLayer);
  });
  const all = d.segments.flat().map(([x, y]) => [y, x]);
  if (all.length) opsMap.fitBounds(L.latLngBounds(all).pad(0.1));
  $("#heat").scrollIntoView({ behavior: "smooth" });
}

/* ------------------------------------------------------------------ about */
fetch("/api/meta").then((r) => r.json()).then((m) => {
  $("#aboutMeta").textContent = `Scale factor (all riders per usable e-ticket): ${m.K.mid.toFixed(1)} on average; ` +
    `${Math.round(m.e_tickets_per_day).toLocaleString()} e-tickets/day. Holidays treated as Sundays: ${m.holidays.join(", ")}.`;
});
