"""Calcule les indicateurs et génère le tableau de bord HTML à partir des données brutes.

Usage :
    python garmin_build.py --data-dir ./data --plan plan_entrainement_trail_2027_v2.xlsx \
        --out tableau_de_bord.html [--hrmax 190] [--hrrest 50]

N'appelle pas Garmin : lit uniquement --data-dir (rempli par garmin_sync.py).
Les métriques par activité sont mises en cache dans data/garmin.duckdb.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import re
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

METRICS_VERSION = 6  # à incrémenter quand le calcul par activité change (vide le cache)
RUN_TYPES = re.compile(r"running|trail|ultra_run")
HIKE_TYPES = re.compile(r"hiking|mountaineering|walking")
STRENGTH_TYPES = re.compile(r"strength|fitness_equipment|hiit|cardio_training|yoga|pilates")
LONG_RUN_MIN = 60     # une sortie de course ≥ 60 min mobiles est analysée comme sortie longue
WARMUP_S = 600        # échauffement exclu de l'analyse de dérive (méthode de Friel)
Z2_LO, Z2_HI = 0.70, 0.78   # zone d'endurance du plan (onglet « Allures & zones »), en % FC max
Z2_MIN_S = 600        # au moins 10 min dans la zone pour mesurer l'efficacité
CLIMB_MIN_GAIN = 50   # D+ minimal en montées franches pour calculer une VAM
DURABLE_PCT = 5       # dérive cardiaque sous laquelle une durée est considérée comme acquise


# --------------------------------------------------------------------------- activités
def load_activities(data: Path) -> pd.DataFrame:
    rows = []
    for p in (data / "raw" / "activities").glob("*.json"):
        a = json.loads(p.read_text(encoding="utf-8"))
        at = a.get("activityType") or {}
        ev = a.get("eventType") or {}
        rows.append({
            "activity_id": str(a.get("activityId")),
            "name": a.get("activityName") or "",
            "start": pd.to_datetime(a.get("startTimeLocal")),
            "type": at.get("typeKey", "") if isinstance(at, dict) else str(at),
            "event": ev.get("typeKey", "") if isinstance(ev, dict) else str(ev),
            "distance_km": (a.get("distance") or 0) / 1000,
            "duration_s": a.get("duration") or 0,
            "moving_s": a.get("movingDuration") or a.get("duration") or 0,
            "elev_gain_m": a.get("elevationGain"),
            "avg_hr": a.get("averageHR"),
            "max_hr": a.get("maxHR"),
        })
    df = pd.DataFrame(rows)
    if df.empty:
        raise SystemExit(f"Aucune activité dans {data}/raw/activities : lance garmin_sync.py d'abord.")
    df["date"] = df["start"].dt.normalize()
    df["is_run"] = df["type"].str.contains(RUN_TYPES)
    df["is_hike"] = df["type"].str.contains(HIKE_TYPES) & ~df["is_run"]
    df["is_strength"] = df["type"].str.contains(STRENGTH_TYPES)
    return df.sort_values("start").reset_index(drop=True)


# --------------------------------------------------------------------------- FIT
def read_fit_records(zip_path: Path) -> pd.DataFrame | None:
    """Extrait les points 'record' du FIT contenu dans le ZIP d'origine Garmin."""
    import fitdecode
    with zipfile.ZipFile(zip_path) as z:
        fits = [n for n in z.namelist() if n.lower().endswith(".fit")]
        if not fits:
            return None  # activité importée en GPX/TCX : on se rabat sur le résumé
        raw = z.read(fits[0])
    rows = []
    with fitdecode.FitReader(io.BytesIO(raw), check_crc=fitdecode.CrcCheck.WARN) as fr:
        for frame in fr:
            if frame.frame_type != fitdecode.FIT_FRAME_DATA or frame.name != "record":
                continue
            def g(*names):
                for n in names:
                    if frame.has_field(n):
                        v = frame.get_value(n)
                        if v is not None:
                            return v
                return None
            rows.append({
                "t": g("timestamp"),
                "hr": g("heart_rate"),
                "dist": g("distance"),
                "alt": g("enhanced_altitude", "altitude"),
                "speed": g("enhanced_speed", "speed"),
            })
    df = pd.DataFrame(rows).dropna(subset=["t"])
    if len(df) < 30:
        return None
    df["t"] = pd.to_datetime(df["t"], utc=True)
    return df.drop_duplicates("t").sort_values("t").reset_index(drop=True)


def minetti_cost(grade: np.ndarray) -> np.ndarray:
    """Coût énergétique de la course selon la pente (Minetti et al. 2002, J Appl Physiol), J/kg/m."""
    i = np.clip(grade, -0.45, 0.45)
    return 155.4 * i**5 - 30.4 * i**4 - 43.3 * i**3 + 46.3 * i**2 + 19.5 * i + 3.6


def activity_metrics(rec: pd.DataFrame, hrmax: float, hrrest: float) -> dict:
    """Charge (TRIMP), allure ajustée à la pente, dérive cardiaque, tenue d'allure en fin de sortie."""
    df = rec.set_index("t")[["hr", "dist", "alt", "speed"]].astype(float)
    # grille d'1 s ; on n'interpole que les trous ≤ 10 s (au-delà = pause)
    grid = df.resample("1s").mean()
    grid = grid.interpolate(limit=10, limit_area="inside")
    out: dict = {}

    hr = grid["hr"]
    out["fit_max_hr"] = float(hr.max()) if hr.notna().any() else None
    if hr.notna().sum() > 60:
        hrr = ((hr - hrrest) / (hrmax - hrrest)).clip(0, 1)
        # TRIMP de Banister (coefficient homme 1,92) ; 1 point par seconde = 1/60 min
        out["trimp"] = float((hrr * 0.64 * np.exp(1.92 * hrr)).sum() / 60)
    else:
        out["trimp"] = None

    if grid["dist"].notna().sum() < 120:
        return out
    dist = grid["dist"]
    spd = grid["speed"] if grid["speed"].notna().sum() > 60 else dist.diff()
    spd = spd.rolling(15, center=True, min_periods=5).mean()
    alt = grid["alt"].rolling(31, center=True, min_periods=5).median() if grid["alt"].notna().any() else None
    if alt is not None:
        d_alt = alt.shift(-15) - alt.shift(15)
        d_dist = dist.shift(-15) - dist.shift(15)
        grade = (d_alt / d_dist).where(d_dist > 15, 0).fillna(0).clip(-0.45, 0.45)
        pos = alt.diff().clip(lower=0)
        out["fit_elev_gain"] = float(pos[pos < 5].sum())  # D+ lissé, sans les sauts du baro
    else:
        grade = pd.Series(0.0, index=grid.index)
    gap = spd * minetti_cost(grade.to_numpy()) / 3.6       # vitesse équivalente sur le plat
    moving = (spd > 0.3) & gap.notna()
    m = pd.DataFrame({"gap": gap, "hr": hr})[moving]
    out["moving_min_fit"] = len(m) / 60

    # Efficacité en endurance : allure ajustée quand la FC est dans la zone d'endurance du plan
    # (70-78 % FC max), échauffement exclu. Si elle baisse à FC égale, le moteur progresse.
    z = m.iloc[WARMUP_S:]
    z = z[(z["hr"] >= Z2_LO * hrmax) & (z["hr"] < Z2_HI * hrmax)]
    if len(z) >= Z2_MIN_S:
        out["z2_gap_pace"] = float(1000 / z["gap"].mean())
        out["z2_hr"] = float(z["hr"].mean())
        out["z2_min"] = len(z) / 60

    # Montées : segments continus de pente ≥ 5 % d'au moins 2 min et 25 m de D+.
    # VAM = mètres gagnés par heure sur ces segments (course ou marche rapide confondues).
    if alt is not None:
        up = ((grade >= 0.05) & (spd > 0.2)).astype(float)
        up = up.rolling(31, center=True, min_periods=1).median() > 0.5  # ignore les replats < 15 s
        seg = (up != up.shift()).cumsum()
        gain = secs = 0.0
        hrs = []
        for idx in up[up].groupby(seg[up]).groups.values():
            a_seg = alt.loc[idx].dropna()
            if len(idx) < 120 or len(a_seg) < 2:
                continue
            g = float(a_seg.iloc[-1] - a_seg.iloc[0])
            if g < 25:
                continue
            gain += g
            secs += len(idx)
            hrs.append(hr.loc[idx])
        if gain >= CLIMB_MIN_GAIN:
            out["vam"] = gain / secs * 3600
            out["climb_gain"] = gain
            out["climb_min"] = secs / 60
            h = pd.concat(hrs).dropna()
            out["climb_hr"] = float(h.mean()) if len(h) > 60 else None

    if len(m) / 60 >= LONG_RUN_MIN:
        m = m.iloc[WARMUP_S:]
        cut = len(m) * 2 // 3
        early = m["gap"].iloc[:cut].mean()
        late = m["gap"].iloc[cut:].mean()
        out["pace_hold_pct"] = float((late / early - 1) * 100)    # < 0 = ralentissement
        mh = m.dropna(subset=["hr"])
        if len(mh) > 1200:
            h1, h2 = mh.iloc[: len(mh) // 2], mh.iloc[len(mh) // 2:]
            ef1 = h1["gap"].mean() / h1["hr"].mean()
            ef2 = h2["gap"].mean() / h2["hr"].mean()
            out["decoupling_pct"] = float((ef1 - ef2) / ef1 * 100)   # > 5 % = dérive notable
        out["gap_pace_s_km"] = float(1000 / m["gap"].mean())
    return out


def compute_metrics(acts: pd.DataFrame, data: Path, hrmax: float, hrrest: float) -> pd.DataFrame:
    con = duckdb.connect(str(data / "garmin.duckdb"))
    con.execute("""create table if not exists activity_metrics(
        activity_id varchar, version int, hrmax double, hrrest double, zip_mtime double, payload json)""")
    cache = {r[0]: r for r in con.execute("select * from activity_metrics").fetchall()}
    rows = []
    for aid in acts["activity_id"]:
        z = data / "fit" / f"{aid}.zip"
        mtime = z.stat().st_mtime if z.exists() else -1
        c = cache.get(aid)
        if c and c[1] == METRICS_VERSION and c[2] == hrmax and c[3] == hrrest and c[4] == mtime:
            met = json.loads(c[5])
        else:
            met = {}
            if z.exists():
                try:
                    rec = read_fit_records(z)
                    if rec is not None:
                        met = activity_metrics(rec, hrmax, hrrest)
                except Exception as e:  # un FIT corrompu ne doit pas casser le tableau
                    met = {"error": str(e)[:200]}
            con.execute("delete from activity_metrics where activity_id = ?", [aid])
            con.execute("insert into activity_metrics values (?,?,?,?,?,?)",
                        [aid, METRICS_VERSION, hrmax, hrrest, mtime, json.dumps(met)])
        met["activity_id"] = aid
        rows.append(met)
    con.close()
    m = pd.DataFrame(rows)
    out = acts.merge(m, on="activity_id", how="left")
    for col in ["trimp", "fit_elev_gain", "pace_hold_pct", "decoupling_pct", "gap_pace_s_km",
                "z2_gap_pace", "z2_hr", "z2_min", "vam", "climb_gain", "climb_min", "climb_hr"]:
        if col not in out:
            out[col] = np.nan
    # Sans FIT : TRIMP approché par la FC moyenne (moins précis, signalé dans le tableau)
    out["trimp_source"] = np.where(out["trimp"].notna(), "FIT", None)
    hrr = ((out["avg_hr"] - hrrest) / (hrmax - hrrest)).clip(0, 1)
    approx = out["moving_s"] / 60 * hrr * 0.64 * np.exp(1.92 * hrr)
    fill = out["trimp"].isna() & approx.notna()
    out.loc[fill, "trimp"] = approx[fill]
    out.loc[fill, "trimp_source"] = "FC moyenne"
    out["elev"] = out["elev_gain_m"].fillna(out["fit_elev_gain"])
    return out


# --------------------------------------------------------------------------- quotidien
def _records_with_date(obj):
    """Parcourt un JSON Garmin et rend chaque dict qui porte une date calendaire."""
    if isinstance(obj, dict):
        if "calendarDate" in obj:
            yield obj
        for v in obj.values():
            yield from _records_with_date(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _records_with_date(v)


def _first_number(d: dict, keys: list[str]):
    for k in keys:
        v = d
        for part in k.split("."):
            v = v.get(part) if isinstance(v, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


DAILY_FIELDS = {
    "daily_summaries": {"resting_hr": ["restingHeartRate", "restingHeartRateValue",
                                                "heartRate.restingValue"]},
    "hrv": {"hrv_night": ["lastNightAvg", "hrvSummary.lastNightAvg"],
            "hrv_week": ["weeklyAvg", "hrvSummary.weeklyAvg"]},
    "sleep": {"sleep_score": ["sleepScores.overall.value", "overallSleepScore", "sleepScore",
                              "dailySleepDTO.sleepScores.overall.value"],
              "sleep_h": ["sleepTimeSeconds", "dailySleepDTO.sleepTimeSeconds"]},
    "vo2max": {"vo2max": ["generic.vo2MaxPreciseValue", "generic.vo2MaxValue",
                          "vo2MaxPreciseValue", "vo2MaxValue"]},
}


def load_daily(data: Path) -> pd.DataFrame:
    frames = []
    for name, fields in DAILY_FIELDS.items():
        recs = {}
        files = sorted((data / "raw" / name).glob("*.json"), key=lambda p: p.stat().st_mtime)
        for p in files:  # du plus ancien au plus récent : la dernière valeur lue gagne
            for r in _records_with_date(json.loads(p.read_text(encoding="utf-8"))):
                vals = {col: _first_number(r, keys) for col, keys in fields.items()}
                if any(v is not None for v in vals.values()):
                    recs.setdefault(r["calendarDate"][:10], {}).update(
                        {k: v for k, v in vals.items() if v is not None})
        if recs:
            frames.append(pd.DataFrame.from_dict(recs, orient="index"))
    if not frames:
        return pd.DataFrame()
    d = pd.concat(frames, axis=1)
    d.index = pd.to_datetime(d.index)
    if "sleep_h" in d:
        d["sleep_h"] = d["sleep_h"] / 3600
    return d.sort_index()


# --------------------------------------------------------------------------- plan
def _parse_duration_min(s) -> float | None:
    if s is None:
        return None
    s = str(s).replace("’", "'")
    m = re.match(r"^\s*(\d+)h(\d{0,2})", s)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2) or 0)
    m = re.match(r"^\s*(\d+)'", s)
    return float(m.group(1)) if m else None


def load_plan(path: Path | None) -> pd.DataFrame:
    if not path or not path.exists():
        return pd.DataFrame()
    import openpyxl
    ws = openpyxl.load_workbook(path, data_only=True)["Plan hebdo"]
    rows = []
    for r in ws.iter_rows(min_row=4, values_only=True):
        if isinstance(r[0], (int, float)) and isinstance(r[1], datetime):
            rows.append({"week": pd.Timestamp(r[1]).normalize(), "plan_week_no": int(r[0]),
                         "block": r[2], "plan_km": r[3], "plan_dplus": r[4],
                         "plan_long_min": _parse_duration_min(r[5]), "plan_sunday": r[9]})
    return pd.DataFrame(rows)


def load_races(path: Path | None) -> list[dict]:
    """Calendrier des courses : onglet « Synthèse », lignes dont la colonne B est une date."""
    if not path or not path.exists():
        return []
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    if "Synthèse" not in wb.sheetnames:
        return []
    races = []
    for r in wb["Synthèse"].iter_rows(min_row=1, values_only=True):
        if len(r) > 6 and isinstance(r[1], datetime) and r[0]:
            races.append({"name": str(r[0]), "date": r[1].strftime("%Y-%m-%d"),
                          "distance": r[4], "dplus": r[5], "role": r[6]})
    return sorted(races, key=lambda x: x["date"])


# --------------------------------------------------------------------------- agrégats
def load_series(acts: pd.DataFrame, end: pd.Timestamp) -> pd.DataFrame:
    """Charge quotidienne, aiguë (EWMA 7 j) et chronique (EWMA 42 j), ratio aigu/chronique."""
    days = pd.date_range(acts["date"].min(), end, freq="D")
    daily = acts.groupby("date")["trimp"].sum().reindex(days, fill_value=0.0)
    s = pd.DataFrame({"trimp": daily})
    # EWMA "à la Banister/Coggan" : alpha = 1 - exp(-1/tau)
    s["atl"] = s["trimp"].ewm(alpha=1 - math.exp(-1 / 7), adjust=False).mean()
    s["ctl"] = s["trimp"].ewm(alpha=1 - math.exp(-1 / 42), adjust=False).mean()
    s["acwr"] = (s["atl"] / s["ctl"]).where(s.index >= days[0] + pd.Timedelta(days=42))
    return s


def weekly(acts: pd.DataFrame, plan: pd.DataFrame) -> pd.DataFrame:
    a = acts.copy()
    a["week"] = a["date"] - pd.to_timedelta(a["date"].dt.day_of_week, unit="D")
    runs = a[a["is_run"]]
    feet = a[a["is_run"] | a["is_hike"]]
    w = pd.DataFrame({
        "km": runs.groupby("week")["distance_km"].sum(),
        "hours": feet.groupby("week")["moving_s"].sum() / 3600,
        "dplus": a[a["is_run"] | a["is_hike"]].groupby("week")["elev"].sum(),
        "runs": runs.groupby("week").size(),
        "strength": a[a["is_strength"]].groupby("week").size(),
        "long_min": runs.groupby("week")["moving_s"].max() / 60,
        "race_km": runs[runs["event"] == "race"].groupby("week")["distance_km"].sum(),
    })
    if not plan.empty:
        w = w.join(plan.set_index("week"), how="outer")
    w = w.sort_index()
    for c in ["km", "hours", "dplus", "runs", "strength", "race_km"]:
        w[c] = w[c].fillna(0)
    return w


def readiness(daily: pd.DataFrame, today: pd.Timestamp) -> tuple[pd.DataFrame, dict]:
    """Forme du jour à partir de la VFC, de la FC de repos et du sommeil.

    VFC : moyenne 7 j comparée à sa plage normale = moyenne 60 j ± 0,5 écart-type
    (plus petit changement significatif, Plews et al. 2013, ici en ms et non en ln).
    FC de repos : moyenne 7 j moins la médiane 60 j ; +5 bpm = signal du plan.
    Sommeil : moyenne des 3 dernières nuits.
    """
    if daily.empty:
        return pd.DataFrame(), {}
    d = daily[daily.index <= today].copy()
    if "hrv_night" in d:
        h = d["hrv_night"]
        d["hrv7"] = h.rolling("7D", min_periods=3).mean()
        base, sd = h.rolling("60D", min_periods=20).mean(), h.rolling("60D", min_periods=20).std()
        d["hrv_lo"], d["hrv_hi"] = base - 0.5 * sd, base + 0.5 * sd
    if "resting_hr" in d:
        r = d["resting_hr"]
        d["rhr_delta"] = r.rolling("7D", min_periods=3).mean() - r.rolling("60D", min_periods=20).median()
    if "sleep_h" in d:
        d["sleep3"] = d["sleep_h"].rolling("3D", min_periods=2).mean()

    recent = d[d.index >= today - pd.Timedelta(days=2)]
    def last(col):
        s = recent[col].dropna() if col in recent else pd.Series(dtype=float)
        return float(s.iloc[-1]) if len(s) else None
    st = {k: last(k) for k in ["hrv7", "hrv_lo", "hrv_hi", "rhr_delta", "sleep3"]}
    flags, severe = [], False
    if st["hrv7"] is not None and st["hrv_lo"] is not None:
        if st["hrv7"] < st["hrv_lo"]:
            flags.append("VFC sous ta plage normale")
        elif st["hrv7"] > st["hrv_hi"]:
            flags.append("VFC au-dessus de ta plage normale")
    if st["rhr_delta"] is not None and st["rhr_delta"] >= 3:
        flags.append(f"FC de repos +{st['rhr_delta']:.0f} bpm")
        severe = st["rhr_delta"] >= 5
    if st["sleep3"] is not None and st["sleep3"] < 6.5:
        flags.append(f"sommeil court ({st['sleep3']:.1f} h sur 3 nuits)")
    known = sum(st[k] is not None for k in ["hrv7", "rhr_delta", "sleep3"])
    if known == 0:
        st["level"], st["label"] = None, "Pas assez de données récentes"
    elif not flags:
        st["level"], st["label"] = "ok", "Feu vert : séance prévue"
    elif len(flags) == 1 and not severe:
        st["level"], st["label"] = "watch", "Prudence : qualité seulement si les sensations suivent"
    else:
        st["level"], st["label"] = "low", "Allège : séance facile ou repos"
    st["flags"] = flags
    cols = [c for c in ["hrv7", "hrv_lo", "hrv_hi", "rhr_delta", "sleep3"] if c in d]
    return d[cols], st


def garmin_hrmax(data: Path) -> float | None:
    """FC max réglée dans Garmin Connect (zones cardiaques), enregistrée par garmin_sync.py."""
    p = data / "raw" / "hr_zones.json"
    if not p.exists():
        return None
    zones = json.loads(p.read_text(encoding="utf-8")) or []
    by_sport = {z.get("sport"): z.get("maxHeartRateUsed") for z in zones if isinstance(z, dict)}
    v = by_sport.get("RUNNING") or by_sport.get("DEFAULT")
    return float(v) if v else None


# --------------------------------------------------------------------------- HTML
def _fmt_pace(s_km):
    if s_km is None or not np.isfinite(s_km):
        return "–"
    return f"{int(s_km // 60)}'{int(round(s_km % 60)):02d}"


def _clean(v):
    if isinstance(v, (float, np.floating)):
        return None if not np.isfinite(v) else round(float(v), 2)
    if isinstance(v, (pd.Timestamp, datetime, date)):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, (np.integer,)):
        return int(v)
    return v


def _records(df: pd.DataFrame) -> list[dict]:
    return [{k: _clean(v) for k, v in r.items()} for r in df.to_dict("records")]


def _plotly_tag() -> str:
    """Intègre plotly.js (paquet python plotly) pour un fichier lisible hors ligne ; sinon CDN."""
    try:
        import plotly
        js = Path(plotly.__file__).parent / "package_data" / "plotly.min.js"
        return "<script>" + js.read_text(encoding="utf-8").replace("</script", "<\\/script") + "</script>"
    except Exception:
        return '<script src="https://cdn.plot.ly/plotly-2.35.2.min.js" charset="utf-8"></script>'


def render(acts, series, wk, daily, params, out: Path, simulated: bool, races=()) -> None:
    today = pd.Timestamp(params["today"])
    cur_week = today - pd.Timedelta(days=today.weekday())
    long_runs = acts[acts["is_run"] & acts["pace_hold_pct"].notna()][
        ["date", "name", "distance_km", "moving_s", "elev", "gap_pace_s_km", "pace_hold_pct",
         "decoupling_pct", "avg_hr"]].copy()
    long_runs["moving_min"] = long_runs.pop("moving_s") / 60
    long_runs["gap_pace"] = long_runs["gap_pace_s_km"].map(_fmt_pace)
    recent = acts.sort_values("start", ascending=False).head(40)[
        ["date", "name", "type", "distance_km", "moving_s", "elev", "avg_hr", "trimp",
         "trimp_source"]].copy()
    recent["moving_min"] = recent.pop("moving_s") / 60

    # --- prépa ultra
    runs = acts[acts["is_run"]]
    z2 = runs[runs["z2_gap_pace"].notna()][["date", "name", "z2_gap_pace", "z2_hr", "z2_min"]].copy()
    z2["trend"] = z2["z2_gap_pace"].rolling(5, min_periods=3).median()
    climbs = acts[(acts["is_run"] | acts["is_hike"]) & acts["vam"].notna()][
        ["date", "name", "vam", "climb_gain", "climb_min", "climb_hr"]].copy()
    climbs["trend"] = climbs["vam"].rolling(5, min_periods=3).median()
    dur = long_runs[long_runs["decoupling_pct"].notna()]
    since90 = today - pd.Timedelta(days=90)
    durable = dur[(dur["date"] >= since90) & (dur["decoupling_pct"] < DURABLE_PCT)]
    past = wk[wk.index < cur_week].tail(4)
    rd_series, rd = readiness(daily, today)

    def median_since(df, col, days):
        s = df[df["date"] >= today - pd.Timedelta(days=days)][col].dropna()
        return float(s.median()) if len(s) else None

    def median_between(df, col, d0, d1):
        s = df[(df["date"] >= today - pd.Timedelta(days=d0)) &
               (df["date"] < today - pd.Timedelta(days=d1))][col].dropna()
        return float(s.median()) if len(s) else None

    ultra = {
        "readiness": rd,
        "readiness_series": _records(rd_series.reset_index(names="date")) if not rd_series.empty else [],
        "z2": _records(z2), "climbs": _records(climbs),
        "kpi": {
            "durable_min": _clean(durable["moving_min"].max()) if len(durable) else None,
            "longest_min": _clean(dur[dur["date"] >= since90]["moving_min"].max()) if len(dur) else None,
            "hours4": _clean(past["hours"].mean()) if len(past) else None,
            "dplus4": _clean(past["dplus"].mean()) if len(past) else None,
            "vam_now": median_since(climbs, "vam", 56), "vam_before": median_between(climbs, "vam", 112, 56),
            "z2_now": median_since(z2, "z2_gap_pace", 42), "z2_before": median_between(z2, "z2_gap_pace", 84, 42),
            "z2_lo": round(Z2_LO * params["hrmax"]), "z2_hi": round(Z2_HI * params["hrmax"]),
            "durable_pct": DURABLE_PCT,
        },
    }

    cw = wk.loc[cur_week] if cur_week in wk.index else pd.Series(dtype=float)
    last = series.iloc[-1]
    payload = {
        "params": params,
        "simulated": simulated,
        "series": _records(series.reset_index(names="date")),
        "weekly": _records(wk.reset_index(names="week")),
        "long_runs": _records(long_runs),
        "recent": _records(recent),
        "daily": _records(daily.reset_index(names="date")) if not daily.empty else [],
        "ultra": ultra,
        "races":[dict(r, days=(pd.Timestamp(r["date"]) - today).days)
                  for r in races if pd.Timestamp(r["date"]) >= today],
        "kpi": {
            "week": cur_week.strftime("%d/%m"),
            "km": _clean(cw.get("km", 0)), "plan_km": _clean(cw.get("plan_km")),
            "dplus": _clean(cw.get("dplus", 0)), "plan_dplus": _clean(cw.get("plan_dplus")),
            "runs": _clean(cw.get("runs", 0)), "strength": _clean(cw.get("strength", 0)),
            "ctl": _clean(last["ctl"]), "atl": _clean(last["atl"]), "acwr": _clean(last["acwr"]),
            "plan_sunday": cw.get("plan_sunday"), "block": cw.get("block"),
        },
    }
    tpl = (Path(__file__).with_name("dashboard_template.html")).read_text(encoding="utf-8")
    html = tpl.replace("/*__DATA__*/null", json.dumps(payload, ensure_ascii=False, default=str))
    html = html.replace("<!--__PLOTLY__-->", _plotly_tag())
    out.write_text(html, encoding="utf-8")


# --------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--plan", default=None, help="xlsx du plan (onglet 'Plan hebdo')")
    ap.add_argument("--out", default="tableau_de_bord.html")
    ap.add_argument("--hrmax", type=float, default=None,
                    help="FC max. Défaut : celle de tes zones Garmin Connect, sinon la 2e "
                         "plus haute FC max observée, au moins 190")
    ap.add_argument("--hrrest", type=float, default=None,
                    help="FC de repos. Défaut : médiane Garmin des 60 derniers jours, sinon 50")
    ap.add_argument("--today", type=date.fromisoformat, default=date.today())
    ap.add_argument("--simulated", action="store_true", help="bandeau « données simulées »")
    a = ap.parse_args()
    data = Path(a.data_dir)

    acts = load_activities(data)
    daily = load_daily(data)
    today = pd.Timestamp(a.today)

    hrrest_src = "saisie"
    hrrest = a.hrrest
    if hrrest is None:
        recent_rhr = daily.get("resting_hr", pd.Series(dtype=float, index=pd.DatetimeIndex([])))
        recent_rhr = recent_rhr[recent_rhr.index >= today - pd.Timedelta(days=60)].dropna()
        hrrest, hrrest_src = ((float(recent_rhr.median()), "Garmin, médiane 60 j")
                              if len(recent_rhr) >= 7 else (50.0, "valeur par défaut"))
    hrmax_src = "saisie"
    hrmax = a.hrmax
    if hrmax is None and (g := garmin_hrmax(data)):
        hrmax, hrmax_src = g, "réglage Garmin Connect"
    if hrmax is None:
        obs = acts["max_hr"].dropna().sort_values(ascending=False)
        second = float(obs.iloc[1]) if len(obs) > 1 else 0.0  # la 1re peut être un artefact
        hrmax = max(190.0, second)
        hrmax_src = "2e FC max observée" if second > 190 else "190 par défaut (plan v2)"

    acts = compute_metrics(acts, data, hrmax, hrrest)
    series = load_series(acts, today)
    plan_path = Path(a.plan) if a.plan else None
    wk = weekly(acts, load_plan(plan_path))
    wk = wk[wk.index <= today + pd.Timedelta(days=7 * 8)]  # 8 semaines de plan à venir max
    params = {"hrmax": hrmax, "hrmax_src": hrmax_src, "hrrest": round(hrrest, 1),
              "hrrest_src": hrrest_src, "today": today.strftime("%Y-%m-%d"),
              "built": datetime.now().strftime("%d/%m/%Y %H:%M"),
              "n_acts": len(acts), "n_fit": int((acts["trimp_source"] == "FIT").sum()),
              "first": acts["date"].min().strftime("%d/%m/%Y")}
    render(acts, series, wk, daily, params, Path(a.out), a.simulated, load_races(plan_path))
    print(f"OK : {a.out} ({len(acts)} activités, FC max {hrmax:.0f} [{hrmax_src}], "
          f"FC repos {hrrest:.0f} [{hrrest_src}])")


if __name__ == "__main__":
    main()
