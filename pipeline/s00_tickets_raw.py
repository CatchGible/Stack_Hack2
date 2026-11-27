"""Step 0: load the ticket CSV straight from the zip (never unpacked to disk) into Parquet."""
import subprocess
from common import TICKETS_ZIP, OUT, con

c = con()
proc = subprocess.Popen(["unzip", "-p", str(TICKETS_ZIP), "October-Delhi.csv"], stdout=subprocess.PIPE)
# DuckDB reads the CSV from the unzip pipe.
c.execute(f"""
CREATE TABLE t AS
SELECT row_number() OVER () AS ticket_id, *
FROM read_csv('/dev/fd/{proc.stdout.fileno()}', header=true, nullstr='NULL',
              types={{'amount':'DOUBLE','created_at':'TIMESTAMPTZ','passenger_count':'INT'}})
""")
proc.wait()
c.execute(f"""
COPY (
  SELECT ticket_id, passenger_count, amount, NULLIF(trim(vehicle_number),'') AS vehicle_number,
         route, start_stop_name, end_stop_name, is_ac, created_at,
         epoch(created_at)::BIGINT AS ts, created_at::DATE AS day
  FROM t
) TO '{OUT}/tickets_raw.parquet' (FORMAT parquet)
""")
print(c.sql(f"SELECT count(*), min(day), max(day) FROM '{OUT}/tickets_raw.parquet'"))
