"""Collecte des données Garmin via la Personal API officielle (client Python de Garmin).

Usage :
    python garmin_sync.py --data-dir ./data            # incrémental
    python garmin_sync.py --data-dir ./data --full     # re-parcourt toute la liste d'activités
    python garmin_sync.py --data-dir ./data --since 2025-11-01

La clé n'est jamais passée en argument ni affichée. Elle est lue, dans cet ordre :
  1. le fichier donné par --key-file ;
  2. la variable d'environnement GARMIN_PERSONAL_API_KEY ;
  3. le fichier par défaut du client officiel : ~/.config/garmin/connect-personal-api-key

Tout est stocké en brut (JSON + ZIP d'origine) dans --data-dir, ce qui permet de relancer
le calcul sans rappeler Garmin. Le script reprend là où il s'est arrêté.
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import date, timedelta
from pathlib import Path

LOG = logging.getLogger("garmin_sync")

PAGE = 100            # taille de page de la recherche d'activités
PAUSE_S = 1.0         # pause entre deux appels : Garmin ne publie pas de quota
BACKOFF_S = (30, 90, 300)
CHUNK_DAYS = 28       # plus petite limite constatée (pas/stress) : on l'applique partout


class Api:
    """Enveloppe : jeton, pauses, reprise sur 401/429/5xx."""

    def __init__(self, key_file: str | None):
        from garmin_personal_api import (GarminPersonalApiClient, PersonalApiAuthenticator,
                                         resolve_api_key)
        self._key = resolve_api_key(key_file=key_file) if key_file else resolve_api_key()
        self._auth = PersonalApiAuthenticator()
        self._client = GarminPersonalApiClient(self._auth.obtain_token(self._key).access_token)
        self.calls = 0

    def _refresh(self) -> None:
        tok = self._auth.obtain_token(self._key, force_refresh=True)
        self._client.update_bearer_token(tok.access_token)

    def call(self, method: str, *args, **kwargs):
        from garmin_personal_api.errors import HttpError
        refreshed = False
        for attempt in range(len(BACKOFF_S) + 1):
            time.sleep(PAUSE_S)
            self.calls += 1
            try:
                return getattr(self._client, method)(*args, **kwargs)
            except HttpError as e:
                if e.status_code == 401 and not refreshed:
                    refreshed = True
                    self._refresh()
                    continue
                if e.status_code in (429, 500, 502, 503, 504) and attempt < len(BACKOFF_S):
                    LOG.warning("HTTP %s sur %s, nouvel essai dans %ss", e.status_code, method,
                                BACKOFF_S[attempt])
                    time.sleep(BACKOFF_S[attempt])
                    continue
                raise
        raise RuntimeError("unreachable")


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)  # écriture atomique : un arrêt brutal ne laisse pas de fichier tronqué


def sync_activities(api, data: Path, full: bool) -> list[dict]:
    """Parcourt la liste (la plus récente d'abord) et stocke chaque résumé.

    En incrémental, s'arrête dès qu'une page entière est déjà connue.
    """
    adir = data / "raw" / "activities"
    adir.mkdir(parents=True, exist_ok=True)
    known = {p.stem for p in adir.glob("*.json")}
    new: list[dict] = []
    start = 0
    while True:
        page = api.call("search_activities", start=start, limit=PAGE) or []
        if not page:
            break
        fresh = 0
        for act in page:
            aid = str(act.get("activityId"))
            if aid not in known:
                fresh += 1
                new.append(act)
            _write_json(adir / f"{aid}.json", act)  # réécrit : les noms/types peuvent changer
        LOG.info("activités %d-%d : %d nouvelles", start, start + len(page) - 1, fresh)
        if not full and fresh == 0:
            break
        if len(page) < PAGE:
            break
        start += len(page)
    return new


def sync_files(api, data: Path) -> None:
    """Télécharge le fichier d'origine (ZIP contenant le FIT) des activités qui n'en ont pas."""
    adir, fdir = data / "raw" / "activities", data / "fit"
    fdir.mkdir(parents=True, exist_ok=True)
    missing = data / "fit" / "_sans_fichier.json"
    skip = set(json.loads(missing.read_text())) if missing.exists() else set()
    from garmin_personal_api.errors import HttpError
    todo = [p.stem for p in adir.glob("*.json")
            if not (fdir / f"{p.stem}.zip").exists() and p.stem not in skip]
    LOG.info("%d fichiers d'activité à télécharger", len(todo))
    for i, aid in enumerate(sorted(todo, reverse=True), 1):
        try:
            blob = api.call("download_activity", aid)
        except HttpError as e:
            if e.status_code in (400, 404):  # activité saisie à la main, sans fichier
                skip.add(aid)
                _write_json(missing, sorted(skip))
                continue
            raise
        tmp = fdir / f"{aid}.tmp"
        tmp.write_bytes(blob)
        tmp.replace(fdir / f"{aid}.zip")
        if i % 25 == 0:
            LOG.info("  %d/%d", i, len(todo))


DAILY = {
    # nom -> méthode du client officiel (toutes prennent une plage de dates inclusive)
    "daily_summaries": "get_daily_summaries",   # FC de repos, stress, pas...
    "hrv": "get_daily_hrv_summaries",
    "sleep": "get_daily_sleep_summaries",
    "vo2max": "get_daily_vo2_max",
}


def sync_daily(api, data: Path, since: date) -> None:
    """Données quotidiennes par tranches de 28 jours, nommées par leur date de début.

    Une tranche est redemandée si elle était incomplète au dernier passage, ou si elle
    touche les 3 derniers jours (les nuits récentes peuvent encore être complétées).
    """
    today = date.today()
    for name, method in DAILY.items():
        ddir = data / "raw" / name
        cur = since
        while cur <= today:
            end = min(cur + timedelta(days=CHUNK_DAYS - 1), today)
            path = ddir / f"{cur.isoformat()}.json"
            stored_end = None
            if path.exists():
                stored_end = json.loads(path.read_text(encoding="utf-8")).get("end")
            if stored_end != end.isoformat() or end >= today - timedelta(days=3):
                try:
                    payload = api.call(method, cur, end)
                    _write_json(path, {"start": cur.isoformat(), "end": end.isoformat(),
                                       "data": payload})
                except Exception as e:  # une métrique absente ne doit pas bloquer le reste
                    LOG.warning("%s %s→%s ignoré : %s", name, cur, end, e)
            cur = end + timedelta(days=1)
        LOG.info("%s à jour depuis %s", name, since)


def sync_hr_zones(api, data: Path) -> None:
    """Zones cardiaques réglées dans Garmin Connect (dont la FC max), lues par garmin_build.py."""
    try:
        _write_json(data / "raw" / "hr_zones.json", api.call("get_heart_rate_zones"))
    except Exception as e:
        LOG.warning("zones cardiaques ignorées : %s", e)


def first_activity_date(data: Path) -> date | None:
    dates = []
    for p in (data / "raw" / "activities").glob("*.json"):
        s = json.loads(p.read_text(encoding="utf-8")).get("startTimeLocal")
        if s:
            dates.append(date.fromisoformat(s[:10]))
    return min(dates) if dates else None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--key-file", default=None, help="fichier contenant uniquement la clé")
    ap.add_argument("--full", action="store_true", help="re-parcourir toute la liste d'activités")
    ap.add_argument("--since", type=date.fromisoformat, default=None,
                    help="début des données quotidiennes (défaut : 1re activité)")
    ap.add_argument("--no-files", action="store_true", help="ne pas télécharger les FIT")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    if not a.verbose:
        # le client officiel journalise chaque GET en INFO : on garde nos messages seulement
        logging.getLogger("garmin_personal_api").setLevel(logging.WARNING)

    data = Path(a.data_dir)
    api = Api(a.key_file)
    first_run = not (data / "raw" / "activities").exists()
    sync_activities(api, data, full=a.full or first_run)
    if not a.no_files:
        sync_files(api, data)
    since = a.since or first_activity_date(data) or (date.today() - timedelta(days=365))
    sync_daily(api, data, since)
    sync_hr_zones(api, data)
    LOG.info("terminé : %d appels à l'API", api.calls)


if __name__ == "__main__":
    main()
