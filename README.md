# How crowded is my bus?

**Team Namma Metro · Delhi Transport Stack Hackathon, Phase 1 · Problem 2: Crowdedness-aware journey planner**

## Start here

1. **Read the report: [report.pdf](report.pdf).** It explains what we built, how the
   crowding numbers are worked out, how we checked them, and where they are weakest.
2. **Try the website: [drunkboba-delhi-bus-crowding.static.hf.space](https://drunkboba-delhi-bus-crowding.static.hf.space).**
   Pick one of the example trips, or open the *Operator view* tab to see which routes are packed at each hour.

The website is a free, always-on copy of the app. Its trip planner covers 26 example trips and
four departure times (08:30, 13:00, 18:00, 21:00). The operator view is complete. The full app,
which plans any trip at any time, runs on your own computer (see [Running it yourself](#running-it-yourself)).

![The trip planner: Connaught Place to Anand Vihar at 6 pm on a weekday](docs/figures/app_commuter.png)

## What this is

Journey planners tell you which bus is fastest, but not whether you'll get a seat or be squeezed
in by the door. We wanted to show both.

We used two sources of data from October 2026:

- **2.56 million e-tickets.** Each one says where someone got on, where they planned to get off, and when.
- **31 days of bus GPS.** This tells us how many buses really ran and how fast they moved.

From these we estimate how many people are on board each bus, on each stretch of road between two
stops, for every hour of the day, on weekdays, Saturdays and Sundays. We turn that number into one
of three labels anyone can read at a glance: **Seats available**, **Standing room** or **Crowded**.

There are two screens:

- **For commuters**, a trip planner that shows the crowding label next to each option. It lets you
  slide between "fastest" and "most comfortable". It also tells you if leaving 10 minutes later gets
  you a seat, and how long the same trip takes when the roads are quiet.
- **For bus operators**, a view of the whole network hour by hour: which roads are crowded, which
  routes are most overloaded, and roughly how many extra buses would fix each one.

## What we found

- **Tickets can be placed accurately.** We matched 97% of tickets to a route and to both of their
  stops. When we checked against GPS, the stop printed on the ticket was within one stop of where
  the bus actually was 93.5% of the time.
- **E-tickets are much more popular on some routes than others, and bus stop times show it.**
  On routes where few people use e-tickets, each e-ticket goes with 47 extra seconds at the stop;
  on routes where many do, just 3 seconds. That tells us how many real passengers each e-ticket
  stands for on each route. Without this, one busy route came out at 385 people per bus, which is
  impossible.
- **The estimates are stable.** The first and second halves of October give the same crowding
  label for 85% of the stretches and hours we have plenty of data for.
- **The familiar patterns show up.** Weekday rush hours peak at 9 am and 6 pm. Buses are about
  30 times more likely to be crowded at 8–10 am than at midday. Sunday has about half the
  passengers of a weekday. The two October holidays (Gandhi Jayanti and Dussehra) stand out in the
  data without us telling the model about them.
- **Real travel times beat the timetable.** For trips we held back for testing, our GPS-based times
  were off by 14% on a typical trip, against 25% for the timetable. At 6 pm, buses take 1.6 times
  as long as scheduled.

The report covers each of these in detail, along with the assumptions behind them.

## How it works, in four steps

1. **Put every ticket on the map.** Ticket stop names are spelled differently from the official
   stop list ("Jait Pur Xing" vs "Badarpur / Jaitpur Crossing"). We match them by name, and also by
   where the bus's GPS was when the ticket was sold.
2. **Count who is on board.** A ticket from stop A to stop D means one more person on the bus
   between A and B, B and C, and C and D. Adding up all the tickets gives the number of ticket
   holders on each stretch, each hour.
3. **Count how many buses ran.** GPS tells us how many buses passed each stretch each hour.
   Dividing passengers by buses gives passengers per bus.
4. **Scale up to everyone.** E-tickets are only some of the riders: cash tickets, passes and free
   rides for women aren't in the data. We scale each route up so that the city total matches DTC's
   published figure of 24.3 lakh riders a day, using the stop-time evidence above to scale each
   route by the right amount.

Every estimate also carries a confidence label (high, medium or low) based on how much data is
behind it, and the website shows it.

## Running it yourself

You need Python 3.10 or newer and about 2 GB of free memory.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

The app reads about 130 MB of pre-computed tables from `data/processed/`. These are too big for
git, so you have two ways to get them:

- **Use our copy.** Ask the team for `app-data.zip` (about 116 MB), unzip it in this folder,
  and it creates `data/processed/`.
- **Rebuild everything from the raw hackathon data (about 45 minutes).** Put the GPS archive at
  `ps1/delhi-dtc-bus-gtfs-rt-2026-10.7z`, the ticket file at `ps2/October-Delhi.csv.zip`, and the
  static GTFS folder from delhi.transportstack.in at `ps2/delhi_buses_static_gtfs_v1/`. Install
  7-Zip (`brew install sevenzip` on a Mac, `apt install 7zip` on Ubuntu), then run:

  ```bash
  PYTHON=.venv/bin/python ./run_pipeline.sh
  ```

  Don't worry about disk space: the 124 GB of GPS data is unpacked one day at a time (about 5 GB),
  summarised, and deleted.

Then start the app:

```bash
uvicorn app.main:app --port 8000
```

Open <http://localhost:8000>. The first start takes about a minute while it builds a cache.

The app also has an API. Interactive docs are at <http://localhost:8000/docs>. For example:

```bash
curl "http://localhost:8000/api/journeys?from=Connaught%20Place&to=Anand%20Vihar%20ISBT&depart=2026-10-27T18:00&comfort=0.5"
```

`from` and `to` take a bus stop name or a `lat,lon` pair. `comfort` goes from 0 (fastest) to 1
(most comfortable).

### Updating the website

The website is generated from the same data. After any change, rebuild it and upload it to a
Hugging Face Space (you need to be logged in with `hf auth login`):

```bash
python tools/export_static.py
python deploy/upload_space.py <your-username>/<space-name> --static
```

If you have a paid Hugging Face account or any Docker host, `deploy/make_bundle.sh` packages the
full app instead, so it can plan any trip online.

## What's in this repository

| Folder | What's inside |
|---|---|
| `pipeline/` | The steps that turn raw tickets and GPS into crowding tables, one script per step, in order (`s00` to `s06`). `model.py` holds the crowding model and every assumption, with comments. |
| `app/` | The web server and the trip planner. |
| `web/` | The two screens (plain HTML and JavaScript, nothing to build). |
| `tools/` | The script that builds the static website. |
| `deploy/` | Scripts and a Dockerfile for putting the app online. |
| `docs/` | The LaTeX source of the report (`report.tex`), its figures, and all validation numbers in `validation_results.json`. |

To try a different assumption, change the numbers at the top of `pipeline/model.py` and rerun
steps 5 and 6 of the pipeline. Examples: total daily riders, bus seats and capacity, or how many
people get off a stop early.

## Data

The ticket and GPS data come from Transport Stack / IIIT-Delhi, released for this hackathon. The
bus routes and stops (static GTFS) come from delhi.transportstack.in. Published ridership and bus
capacity figures are cited in the report. The raw data is not included in this repository.
