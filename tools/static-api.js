/* Static-site shim: answers the app's /api/* requests from pre-built JSON files in data/.
   Built by tools/export_static.py. The web app itself (app.js) is unchanged. */
(function () {
  const realFetch = window.fetch.bind(window);
  const root = document.currentScript.src.replace(/static-api\.js.*$/, "");
  const LV = { "0": "seats", "1": "standing", "2": "crowded", "-1": null };
  const cache = {};
  const getJSON = (p) => (cache[p] ||= realFetch(root + p).then((r) => {
    if (!r.ok) throw new Error("missing " + p);
    return r.json();
  }));
  const reply = (obj, status = 200) =>
    new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
  const norm = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();

  async function index() { return getJSON("data/trips_index.json"); }

  function findPlace(ix, text) {
    const t = norm(text);
    if (!t) return null;
    let best = null, bestLen = 0;
    for (const p of ix.places) {
      for (const a of [p.label, p.short, ...p.aliases].map(norm)) {
        if (a && (t.includes(a) || (t.length >= 3 && a.includes(t))) && a.length > bestLen) { best = p; bestLen = a.length; }
      }
    }
    return best;
  }

  function daytypeOf(dateStr, holidays) {
    if ((holidays || []).includes(dateStr)) return "sunday";
    const d = new Date(dateStr + "T12:00:00");
    return d.getDay() === 0 ? "sunday" : d.getDay() === 6 ? "saturday" : "weekday";
  }

  const nearest = (list, v, f) => list.reduce((a, b) => (Math.abs(f(b) - v) < Math.abs(f(a) - v) ? b : a));
  const mins = (hhmm) => { const [h, m] = hhmm.split(":").map(Number); return h * 60 + m; };

  async function journeys(q) {
    const [ix, meta] = await Promise.all([index(), getJSON("data/meta.json")]);
    const a = findPlace(ix, q.get("from")), b = findPlace(ix, q.get("to"));
    const list = ix.trips.map(([x, y]) => `${ix.places.find((p) => p.key === x).short} → ${ix.places.find((p) => p.key === y).short}`);
    const tripOK = a && b && ix.trips.some(([x, y]) => x === a.key && y === b.key);
    if (!tripOK) {
      return reply({ detail: "This free static demo covers a set of example trips. Pick one of the examples under the form " +
        "(the full app plans any trip)." }, 404);
    }
    const dep = q.get("depart") || `${ix.dates.weekday}T18:00`;
    const [date, tm] = dep.split("T");
    const dt = daytypeOf(date, meta.holidays);
    const t = nearest(ix.times, mins((tm || "18:00").slice(0, 5)), mins);
    const cf = nearest(ix.comforts, +(q.get("comfort") ?? 0.5), (x) => x);
    const file = await getJSON(`data/trips/${a.key}__${b.key}.json`);
    const res = structuredClone(file.results[`${dt}|${t}|${cf}`]);
    for (const o of res.options) for (const l of o.legs) if (l.type === "bus") l.geometry = file.geom[l.geometry] || [];
    if ((tm || "").slice(0, 5) !== t) res.static_note = `Static demo: showing the ${t} departure.`;
    return reply(res);
  }

  window.fetch = async (url, opts) => {
    if (typeof url !== "string" || !url.startsWith("/api/")) return realFetch(url, opts);
    const u = new URL(url, location.origin);
    const q = u.searchParams, p = u.pathname;
    try {
      if (p === "/api/meta") return reply(await getJSON("data/meta.json"));
      if (p === "/api/operator/hourly") return reply(await getJSON(`data/hourly_${q.get("daytype")}.json`));
      if (p === "/api/operator/top") {
        const d = await getJSON(`data/top_${q.get("daytype")}.json`);
        return reply((d[q.get("hour")] || []).slice(0, +(q.get("n") || 20)));
      }
      if (p === "/api/operator/network") {
        const [g, d] = await Promise.all([getJSON("data/netgeom.json"),
          getJSON(`data/net_${q.get("daytype")}_${q.get("hour")}.json`).catch(() => [])]);
        return reply(d.map(([i, l, x, b, nr]) => ({ c: g[i], l: LV[l], x, b, nr })));
      }
      if (p.startsWith("/api/route/")) {
        const d = await getJSON(`data/route/${decodeURIComponent(p.slice(11))}.json`);
        const day = d.by_day[q.get("daytype")] || d.by_day.weekday;
        const { by_day, ...rest } = d;
        return reply({ ...rest, daytype: q.get("daytype"), seats: day.seats, capacity: day.capacity,
          load: day.load, level: day.level.map((row) => row.map((c) => LV[c])) });
      }
      if (p === "/api/places") {
        const ix = await index(), t = norm(q.get("q"));
        return reply(ix.places.filter((pl) => [pl.label, pl.short, ...pl.aliases].some((s) => norm(s).includes(t)))
          .map((pl) => ({ name: pl.short, lat: pl.lat, lon: pl.lon })));
      }
      if (p === "/api/journeys") return journeys(q);
    } catch (e) {
      return reply({ detail: "Not available in the static demo." }, 404);
    }
    return reply({ detail: "Not available in the static demo." }, 404);
  };

  /* Example-trip chips under the form, so visitors know what the static copy covers. */
  document.addEventListener("DOMContentLoaded", async () => {
    const form = document.querySelector("#planForm");
    if (!form) return;
    const ix = await index();
    const box = document.createElement("div");
    box.className = "examples";
    box.innerHTML = `<div class="hint">Static demo: example trips (times snap to ${ix.times.join(", ")}):</div>` +
      ix.trips.slice(0, ix.trips.length / 2).map(([x, y]) => {
        const A = ix.places.find((p) => p.key === x).short, B = ix.places.find((p) => p.key === y).short;
        return `<button type="button" class="chip ex" data-a="${A}" data-b="${B}">${A} ⇄ ${B}</button>`;
      }).join("");
    form.appendChild(box);
    box.addEventListener("click", (e) => {
      const btn = e.target.closest("button.ex");
      if (!btn) return;
      const from = document.querySelector("#from"), to = document.querySelector("#to");
      // clicking the same chip again swaps direction
      if (from.value === btn.dataset.a && to.value === btn.dataset.b) { from.value = btn.dataset.b; to.value = btn.dataset.a; }
      else { from.value = btn.dataset.a; to.value = btn.dataset.b; }
      form.requestSubmit();
    });
    const st = document.createElement("style");
    st.textContent = ".examples{margin:8px 0 4px;display:flex;flex-wrap:wrap;gap:4px}.examples .hint{width:100%}" +
      ".chip.ex{border:1px solid var(--line);cursor:pointer;font:inherit;font-size:12px;font-weight:600}" +
      ".chip.ex:hover{background:#eaf1fb}";
    document.head.appendChild(st);
  });
})();
