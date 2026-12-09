"""Génère un jeu de données SIMULÉ au format de garmin_sync.py, pour tester sans clé.

Écrit de vrais fichiers FIT (via fit-tool) dans des ZIP, comme ceux de Garmin.
Usage : python demo_data.py --data-dir ./demo --today 2026-12-08
"""
from __future__ import annotations

import argparse
import io
import json
import math
import random
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


def fit_bytes(start: datetime, secs: int, base_speed: float, hr0: float, fatigue: float,
              hills: float) -> bytes:
    from fit_tool.fit_file_builder import FitFileBuilder
    from fit_tool.profile.messages.file_id_message import FileIdMessage
    from fit_tool.profile.messages.record_message import RecordMessage
    from fit_tool.profile.profile_type import FileType, Manufacturer
    b = FitFileBuilder(auto_define=True)
    fid = FileIdMessage()
    fid.type = FileType.ACTIVITY
    fid.manufacturer = Manufacturer.DEVELOPMENT.value
    fid.product = 0
    fid.time_created = round(start.timestamp() * 1000)
    fid.serial_number = 1
    b.add(fid)
    dist, alt = 0.0, 50.0
    for s in range(0, secs, 1):
        frac = s / secs
        grade = hills * math.sin(dist / 400)
        spd = base_speed * (1 - fatigue * max(0, frac - 0.5)) * (1 - 2.5 * max(grade, 0)) + random.gauss(0, 0.05)
        spd = max(spd, 0.8)
        dist += spd
        alt += spd * grade
        hr = hr0 + 12 * frac * (1 + fatigue * 2) + 60 * max(grade, 0) + random.gauss(0, 1.5)
        r = RecordMessage()
        r.timestamp = round((start + timedelta(seconds=s)).timestamp() * 1000)
        r.distance = dist
        r.enhanced_altitude = alt
        r.enhanced_speed = spd
        r.heart_rate = int(max(60, min(195, hr)))
        b.add(r)
    return b.build().to_bytes()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="demo")
    ap.add_argument("--today", type=date.fromisoformat, default=date.today())
    ap.add_argument("--weeks", type=int, default=20)
    a = ap.parse_args()
    random.seed(42)
    data = Path(a.data_dir)
    (data / "raw" / "activities").mkdir(parents=True, exist_ok=True)
    (data / "fit").mkdir(parents=True, exist_ok=True)
    start_day = a.today - timedelta(weeks=a.weeks)
    aid = 9_000_000_000
    daily = []
    d = start_day
    while d <= a.today:
        wk = (d - start_day).days // 7
        prog = min(1.0, 0.5 + wk / a.weeks)
        daily.append({"calendarDate": d.isoformat(), "restingHeartRate": 49 + random.randint(-2, 2)
                      + (4 if wk % 4 == 3 else 0)})
        plan = {1: ("trail_running", 45 * prog, 0.3), 3: ("running", 50 * prog, 0.1),
                6: ("trail_running", 75 * prog + wk * 2, 0.4)}
        if d.weekday() in plan and random.random() > 0.1:
            typ, mins, hills = plan[d.weekday()]
            secs = int(mins * 60)
            st = datetime(d.year, d.month, d.day, 8, 30, tzinfo=timezone.utc)
            fatigue = max(0.0, 0.25 - wk * 0.01) if d.weekday() == 6 else 0.05
            blob = fit_bytes(st, secs, 2.9 + 0.01 * wk, 135, fatigue, hills * 0.08)
            aid += 1
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(f"{aid}_ACTIVITY.fit", blob)
            (data / "fit" / f"{aid}.zip").write_bytes(buf.getvalue())
            km = secs * 2.9 / 1000
            act = {"activityId": aid, "activityName": f"Simulé – {typ}",
                   "startTimeLocal": st.strftime("%Y-%m-%d %H:%M:%S"),
                   "activityType": {"typeKey": typ}, "eventType": {"typeKey": "training"},
                   "distance": km * 1000, "duration": secs, "movingDuration": secs,
                   "elevationGain": None, "averageHR": 145, "maxHR": 172}
            (data / "raw" / "activities" / f"{aid}.json").write_text(json.dumps(act))
        if d.weekday() in (0, 4) and random.random() > 0.25:
            aid += 1
            act = {"activityId": aid, "activityName": "Simulé – renfo",
                   "startTimeLocal": f"{d.isoformat()} 19:00:00",
                   "activityType": {"typeKey": "strength_training"},
                   "eventType": {"typeKey": "uncategorized"}, "distance": 0, "duration": 1800,
                   "movingDuration": 1800, "averageHR": 105, "maxHR": 140}
            (data / "raw" / "activities" / f"{aid}.json").write_text(json.dumps(act))
        d += timedelta(days=1)
    (data / "raw" / "daily_summaries").mkdir(parents=True, exist_ok=True)
    (data / "raw" / "daily_summaries" / "demo.json").write_text(json.dumps({"data": daily}))
    print(f"données simulées écrites dans {data}")


if __name__ == "__main__":
    main()
