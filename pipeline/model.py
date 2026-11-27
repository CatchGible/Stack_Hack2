"""Crowding model: ticket flows / bus passes -> expected on-board load per segment and hour.

Notation per cell (route r, segment s = stop seq s -> s+1, day type d, hour h):
  n  = e-ticket passengers on board across the segment, summed over the days of type d
  E  = bus passes over the segment in those days (from GPS; timetable as fallback)
  rate = n / E  = e-ticket riders on board per bus
Sparse cells are shrunk toward a main-effects prior  rate_rh(r,d,h) * seg_factor(r,s,d)
with a Gamma-Poisson update: post = (n + M * prior) / (E + M).
Load per bus (all riders) = K * post, where K expands e-tickets to all riders.
"""
from common import OUT, GPS_OUT, con

# ---- assumptions (documented in docs/technical_note.md) ---------------------------------
DTC_DAILY_RIDERS = {"low": 1_450_000, "mid": 2_429_000, "high": 3_340_000}   # see note for sources
ALIGHT_EARLY, ALIGHT_LATE = 0.15, 0.15     # share of riders leaving one stop before / after the ticketed stop
M_PSEUDO = 8.0                             # prior strength, in bus passes
BUS = {  # seats, rated capacity (seated + standing)
    "12m": {"seats": 37, "capacity": 63},
    "9m": {"seats": 23, "capacity": 36},
}
LEVELS = [("seats", "Seats available"), ("standing", "Standing room"), ("crowded", "Crowded")]
# HOLIDAYS are detected from the data (weekday with < 70% of normal weekday tickets).


def day_types(c):
    c.execute(f"""
    CREATE OR REPLACE TABLE day_type AS
    WITH d AS (SELECT day, count(*) n, dayofweek(day) dow FROM '{OUT}/tickets_raw.parquet' GROUP BY ALL),
    wk AS (SELECT median(n) med FROM d WHERE dow BETWEEN 1 AND 5)
    SELECT day, n AS tickets, dow,
      CASE WHEN dow BETWEEN 1 AND 5 AND n < 0.7 * (SELECT med FROM wk) THEN 'sunday'   -- holiday
           WHEN dow BETWEEN 1 AND 5 THEN 'weekday'
           WHEN dow = 6 THEN 'saturday' ELSE 'sunday' END AS daytype,
      (dow BETWEEN 1 AND 5 AND n < 0.7 * (SELECT med FROM wk)) AS holiday
    FROM d ORDER BY day
    """)
    return c.sql("SELECT * FROM day_type").df()


def build_flows(c, day_filter="TRUE", name="flows"):
    """Ticket riders per (route, seq, daytype, hour) with alighting smear. day_filter applies to t.day."""
    c.execute(f"""
    CREATE OR REPLACE TABLE {name} AS
    WITH t AS (
      SELECT t.route_id, t.board_seq::INT b, t.alight_seq::INT a, t.passenger_count p, t.ts, dt.daytype
      FROM '{OUT}/tickets_clean.parquet' t JOIN day_type dt USING (day)
      WHERE t.status = 'ok' AND ({day_filter})
    ), rs AS (SELECT route_id, seq, sched_off_s FROM '{OUT}/route_stops.parquet'),
    nmax AS (SELECT route_id, max(seq) mx FROM rs GROUP BY 1),
    seg AS (
      SELECT t.route_id, rs.seq, t.daytype, t.p *
        CASE WHEN rs.seq < t.a - 1 THEN 1.0
             WHEN rs.seq = t.a - 1 THEN CASE WHEN t.a - 1 > t.b THEN 1 - {ALIGHT_EARLY} ELSE 1.0 END
             ELSE {ALIGHT_LATE} END AS w,
        t.ts + (rs.sched_off_s - b0.sched_off_s) AS ts_seg
      FROM t JOIN nmax USING (route_id)
      JOIN rs ON rs.route_id = t.route_id AND rs.seq >= t.b
             AND rs.seq <= least(t.a, nmax.mx - 1)
      JOIN rs b0 ON b0.route_id = t.route_id AND b0.seq = t.b
    )
    SELECT route_id, seq, daytype, hour(to_timestamp(ts_seg::BIGINT)) AS hour, sum(w) AS n
    FROM seg WHERE w > 0 GROUP BY ALL
    """)


def _has(c, table):
    return c.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [table]).fetchone()[0] > 0


def build_coverage(c):
    """Stop-detection coverage correction per (route, seq).

    GPS sees a bus 'pass' a stop only if a ping falls within 60 m of it (or it is interpolated
    between two such stops). Comparing detected passes with the number of GPS trips on the route
    (times the share of scheduled trips that serve this stop) gives a correction factor >= 1.
    """
    c.execute(f"""
    CREATE OR REPLACE TABLE coverage AS
    WITH pas AS (SELECT route_id, seq, sum(passes) p FROM '{OUT}/gps_hourly.parquet' GROUP BY 1, 2),
    tr AS (SELECT route_id, count(*) trips FROM read_parquet('{GPS_OUT}/trips_*.parquet')
           WHERE n_pings >= 30 GROUP BY 1),
    sch AS (SELECT route_id, seq, sum(sched_passes) sp FROM '{OUT}/sched_passes.parquet' GROUP BY 1, 2),
    st AS (SELECT route_id, max(sp) sp_max FROM sch GROUP BY 1)
    SELECT pas.route_id, pas.seq,
           least(greatest(tr.trips * coalesce(sch.sp / st.sp_max, 1) / pas.p, 1.0), 3.0) AS cov_factor
    FROM pas JOIN tr USING (route_id) LEFT JOIN sch USING (route_id, seq) LEFT JOIN st USING (route_id)
    WHERE pas.p > 0
    """)


def build_supply(c, day_filter="TRUE", name="supply"):
    """Bus passes per (route, seq, daytype, hour) from GPS, corrected for stop-detection coverage."""
    c.execute("SELECT 1 FROM coverage LIMIT 1") if _has(c, "coverage") else build_coverage(c)
    c.execute(f"""
    CREATE OR REPLACE TABLE {name} AS
    WITH g AS (
      SELECT g.route_id, g.seq, dt.daytype, g.hour, sum(g.passes) * any_value(coalesce(cv.cov_factor, 1)) AS passes
      FROM '{OUT}/gps_hourly.parquet' g JOIN day_type dt USING (day)
      LEFT JOIN coverage cv USING (route_id, seq)
      WHERE g.passes IS NOT NULL AND ({day_filter.replace('t.day', 'g.day')})
      GROUP BY g.route_id, g.seq, dt.daytype, g.hour
    ), ndays AS (
      SELECT dt.daytype, count(DISTINCT g.day) nd FROM '{OUT}/gps_hourly.parquet' g JOIN day_type dt USING (day)
      WHERE ({day_filter.replace('t.day', 'g.day')}) GROUP BY 1
    )
    SELECT g.*, n.nd AS gps_days FROM g JOIN ndays n USING (daytype)
    """)


def build_route_k(c, gamma, scenario="mid", m_trips=30.0):
    """Route-specific expansion factor K_r (all riders per usable e-ticket).

    penetration_r ∝ e_r^(1-γ)  =>  K_r = c * (ē / e_r)^(1-γ), e_r = e-tickets per bus trip (shrunk to ē).
    c is set so that Σ_r K_r * usable_tickets_r per day = published DTC riders per day.
    γ comes from the dwell-time calibration (s045_calibrate.py).
    """
    c.execute(f"""
    CREATE OR REPLACE TABLE route_k AS
    WITH tk AS (
      SELECT route_id, count(*) FILTER (WHERE status='ok') ok_n FROM '{OUT}/tickets_clean.parquet'
      WHERE route_id IS NOT NULL GROUP BY 1
    ), gps AS (   -- trips run in the month: max passes over the first stops
      SELECT route_id, max(p) trips FROM (
        SELECT route_id, seq, sum(passes) p FROM '{OUT}/gps_hourly.parquet' WHERE seq <= 5 GROUP BY 1, 2)
      GROUP BY 1
    ), nd AS (SELECT count(*) nd FROM day_type),
    r AS (
      SELECT ro.route_id, coalesce(tk.ok_n, 0) ok_n,
             greatest(coalesce(gps.trips, 0), 0.5 * ro.sched_trips * (SELECT nd FROM nd)) trips
      FROM '{OUT}/routes.parquet' ro LEFT JOIN tk USING (route_id) LEFT JOIN gps USING (route_id)
    ), ebar AS (SELECT sum(ok_n) / sum(trips) e FROM r),
    k0 AS (
      SELECT r.*, (r.ok_n + {m_trips} * ebar.e) / (r.trips + {m_trips}) e_r,
             power(ebar.e / ((r.ok_n + {m_trips} * ebar.e) / (r.trips + {m_trips})), 1 - {gamma}) k_raw
      FROM r, ebar
    ), norm AS (
      SELECT {DTC_DAILY_RIDERS[scenario]} / (sum(k_raw * ok_n) / (SELECT nd FROM nd)) cst FROM k0
    )
    SELECT k0.*, norm.cst * k0.k_raw AS K FROM k0, norm
    """)
    return c.sql("SELECT * FROM route_k").df()


def build_rates(c, flows="flows", supply="supply", name="rates"):
    """Combine flows and supply into shrunk e-ticket rates and expanded loads (needs route_k)."""
    c.execute(f"""
    CREATE OR REPLACE TABLE {name} AS
    WITH ticket_days AS (
      SELECT daytype, count(*) nd FROM day_type GROUP BY 1
    ), cell_raw AS (
      SELECT coalesce(f.route_id, s.route_id) route_id, coalesce(f.seq, s.seq) seq,
             coalesce(f.daytype, s.daytype) AS daytype, coalesce(f.hour, s.hour) AS hour,
             coalesce(f.n, 0) n,
             -- scale GPS passes to the number of ticket days (GPS can miss a day)
             coalesce(s.passes * td.nd / s.gps_days, 0) AS E
      FROM {flows} f FULL OUTER JOIN {supply} s USING (route_id, seq, daytype, hour)
      LEFT JOIN ticket_days td ON td.daytype = coalesce(f.daytype, s.daytype)
    ), cell0 AS (
      -- Buses on a route mostly run its whole length, so a stretch where GPS saw far fewer
      -- buses than the rest of the route (a stop GPS rarely places) gets a floor on its supply.
      SELECT * EXCLUDE (E), E AS E_gps,
             greatest(E, 0.5 * quantile_cont(E, 0.75) OVER (PARTITION BY route_id, daytype, hour)) AS E
      FROM cell_raw
    ), cell AS (
      -- Second floor: half the timetable's buses. Guards routes whose buses GPS reports under
      -- another route id (tickets show the buses ran; GPS just doesn't label them this route).
      SELECT c0.* EXCLUDE (E),
             greatest(c0.E, 0.5 * coalesce(sp.sched_passes, 0) * td.nd) AS E,
             0.5 * coalesce(sp.sched_passes, 0) * td.nd > c0.E AS supply_from_timetable
      FROM cell0 c0
      LEFT JOIN '{OUT}/sched_passes.parquet' sp USING (route_id, seq, hour)
      LEFT JOIN ticket_days td USING (daytype)
    ), rh AS (   -- route x daytype x hour rate, pooled across segments
      SELECT route_id, daytype, hour, sum(n) / nullif(sum(E), 0) r_rh FROM cell GROUP BY ALL
    ), rd AS (   -- route x daytype rate, and segment factor
      SELECT route_id, daytype, sum(n) / nullif(sum(E), 0) r_rd FROM cell GROUP BY ALL
    ), sf AS (
      SELECT c.route_id, c.seq, c.daytype,
             (sum(c.n) + 1) / (nullif(sum(c.E), 0) * any_value(rd.r_rd) + 1) AS seg_factor
      FROM cell c JOIN rd USING (route_id, daytype) GROUP BY ALL
    )
    SELECT c.*, rh.r_rh, sf.seg_factor, rk.K,
           coalesce(rh.r_rh * sf.seg_factor, 0) AS prior_rate,
           (c.n + {M_PSEUDO} * coalesce(rh.r_rh * sf.seg_factor, 0)) / (c.E + {M_PSEUDO}) AS post_rate,
           c.n / nullif(c.E, 0) AS raw_rate,
           rk.K * (c.n + {M_PSEUDO} * coalesce(rh.r_rh * sf.seg_factor, 0)) / (c.E + {M_PSEUDO}) AS load
    FROM cell c
    LEFT JOIN rh USING (route_id, daytype, hour)
    LEFT JOIN sf USING (route_id, seq, daytype)
    JOIN route_k rk USING (route_id)
    WHERE c.E > 0
    """)


def expansion_factor(c, scenario="mid"):
    """K = published DTC riders/day ÷ e-tickets per day, corrected for tickets we could not place."""
    tot, ok = c.execute(f"""SELECT count(*) / count(DISTINCT day),
        count(*) FILTER (WHERE status='ok') / count(DISTINCT day) FROM '{OUT}/tickets_clean.parquet'""").fetchone()
    return DTC_DAILY_RIDERS[scenario] / tot * (tot / ok), tot, ok


def fresh():
    c = con()
    c.execute("SET threads=6; SET memory_limit='9GB'")
    day_types(c)
    return c
