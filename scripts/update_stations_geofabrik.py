import json
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import socket

import osmium
import requests
import urllib3.util.connection as urllib3_connection

# Certaines machines GitHub n'ont pas d'IPv6 : « Network is unreachable » vers Geofabrik.
# On force l'IPv4 pour tous les téléchargements.
urllib3_connection.allowed_gai_family = lambda: socket.AF_INET

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
BASE = "https://download.geofabrik.de/europe/france"
# Miroir de secours si Geofabrik refuse la connexion (trop de demandes venant de GitHub)
MIRROR = "https://download.openstreetmap.fr/extracts/europe/france"
REGIONS = [
    "alsace", "aquitaine", "auvergne", "basse-normandie", "bourgogne",
    "bretagne", "centre", "champagne-ardenne", "corse", "franche-comte",
    "haute-normandie", "ile-de-france", "languedoc-roussillon", "limousin",
    "lorraine", "midi-pyrenees", "nord-pas-de-calais", "pays-de-la-loire",
    "picardie", "poitou-charentes", "provence-alpes-cote-d-azur", "rhone-alpes",
]

def tags_dict(tags):
    return {tag.k: tag.v for tag in tags}

def coordinates(obj):
    if isinstance(obj, osmium.osm.Node):
        return (obj.location.lat, obj.location.lon) if obj.location.valid() else None
    points = [(n.lat, n.lon) for n in obj.nodes if n.location.valid()]
    if not points:
        return None
    return (sum(p[0] for p in points) / len(points),
            sum(p[1] for p in points) / len(points))

class StationHandler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.items = {}

    def inspect(self, obj):
        tags = tags_dict(obj.tags)
        if tags.get("amenity") != "fuel":
            return
        label = " ".join((tags.get("brand", ""), tags.get("name", ""), tags.get("operator", "")))
        if not re.search(r"total", label, re.I):
            return
        location = coordinates(obj)
        if location is None:
            return
        kind = "node" if isinstance(obj, osmium.osm.Node) else "way"
        osm_id = f"{kind}:{obj.id}"
        name = tags.get("name") or tags.get("brand") or tags.get("operator") or "Station Total"
        self.items[osm_id] = {
            "osm_id": osm_id,
            "nom": name,
            "enseigne": "Total Access" if re.search(r"total\s*access", label, re.I) else "TotalEnergies",
            "adresse": ", ".join(filter(None, [
                tags.get("addr:housenumber"), tags.get("addr:street"),
                tags.get("addr:postcode"), tags.get("addr:city"),
            ])),
            "code_postal": tags.get("addr:postcode", ""),
            "commune": tags.get("addr:city", ""),
            "latitude": float(location[0]),
            "longitude": float(location[1]),
            "horaires": tags.get("opening_hours", ""),
            "osm_url": f"https://www.openstreetmap.org/{kind}/{obj.id}",
        }

    def node(self, obj):
        self.inspect(obj)

    def way(self, obj):
        self.inspect(obj)

def download(url, path):
    """Télécharge un extrait Geofabrik avec reprises sur erreurs temporaires."""
    headers = {"User-Agent": "STATIONS-TOTAL-FRANCE/3.0 (OpenStreetMap data updater)"}
    temporary_path = path.with_suffix(path.suffix + ".part")
    max_attempts = 6
    retryable_statuses = {429, 500, 502, 503, 504}

    for attempt in range(1, max_attempts + 1):
        try:
            size = 0
            with requests.get(url, headers=headers, stream=True, timeout=(30, 300)) as response:
                if response.status_code in retryable_statuses:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = min(int(retry_after), 180) if retry_after else min(15 * (2 ** (attempt - 1)), 180)
                    except ValueError:
                        delay = min(15 * (2 ** (attempt - 1)), 180)
                    raise requests.exceptions.HTTPError(
                        f"Erreur HTTP temporaire {response.status_code}; nouvelle tentative dans {delay}s",
                        response=response,
                    )
                response.raise_for_status()
                with temporary_path.open("wb") as out:
                    for chunk in response.iter_content(1024 * 1024):
                        if chunk:
                            out.write(chunk)
                            size += len(chunk)

            if size < 1024 * 1024:
                raise RuntimeError(f"Extrait anormalement petit : {url}")

            temporary_path.replace(path)
            print(f"Téléchargé {path.name}: {size / 1024 / 1024:.1f} Mio", flush=True)
            return

        except requests.exceptions.RequestException as error:
            if temporary_path.exists():
                temporary_path.unlink()
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status is not None and status not in retryable_statuses:
                raise
            if attempt == max_attempts:
                raise RuntimeError(
                    f"Échec du téléchargement après {max_attempts} tentatives : {url} ({error})"
                ) from error

            retry_after = getattr(getattr(error, "response", None), "headers", {}).get("Retry-After")
            try:
                delay = min(int(retry_after), 180) if retry_after else min(15 * (2 ** (attempt - 1)), 180)
            except ValueError:
                delay = min(15 * (2 ** (attempt - 1)), 180)
            print(
                f"Téléchargement temporairement indisponible ({error}). "
                f"Tentative {attempt + 1}/{max_attempts} dans {delay}s.",
                flush=True,
            )
            time.sleep(delay)
        except Exception:
            if temporary_path.exists():
                temporary_path.unlink()
            raise

def collect_region(region):
    """Télécharge et lit une seule région ; renvoie ses stations candidates."""
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / f"{region}.osm.pbf"
        try:
            download(f"{BASE}/{region}-latest.osm.pbf", path)
        except Exception as error:
            print(f"Geofabrik indisponible pour {region} ({error}) ; essai sur le miroir openstreetmap.fr", flush=True)
            # openstreetmap.fr écrit les noms de régions avec « _ » (champagne_ardenne)
            download(f"{MIRROR}/{region.replace('-', '_')}-latest.osm.pbf", path)
        handler = StationHandler()
        handler.apply_file(str(path), locations=True)
        print(f"{region}: {len(handler.items)} stations candidates", flush=True)
        return handler.items

def publish(unique):
    rows = sorted(unique.values(), key=lambda x: (x["code_postal"], x["commune"], x["nom"]))
    if len(rows) < 500:
        raise RuntimeError(f"Collecte incomplète ou anormale ({len(rows)} stations) : anciennes données conservées")
    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "OpenStreetMap / Geofabrik (extraits régionaux)",
        "count": len(rows),
        "items": rows,
    }
    target = DATA / "stations_osm.json"
    target.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"PUBLICATION PRÊTE: {len(rows)} stations candidates Total / Total Access", flush=True)

def main():
    # --region X --out fichier.json : une seule région (les 22 tournent en même temps sur GitHub)
    # --merge dossier : rassemble les 22 fichiers et prépare la publication
    # sans argument : tout, l'une après l'autre (usage local)
    args = sys.argv[1:]
    if args[:1] == ["--region"]:
        region, out = args[1], Path(args[3] if len(args) > 3 else f"{args[1]}.json")
        if region not in REGIONS:
            raise SystemExit(f"Région inconnue : {region}")
        out.write_text(json.dumps(collect_region(region), ensure_ascii=False), encoding="utf-8")
        return
    if args[:1] == ["--merge"]:
        folder = Path(args[1])
        unique, missing = {}, []
        for region in REGIONS:
            files = list(folder.rglob(f"{region}.json"))
            if not files:
                missing.append(region)
                continue
            unique.update(json.loads(files[0].read_text(encoding="utf-8")))
        if missing:
            raise RuntimeError(f"Régions manquantes : {', '.join(missing)} ; anciennes données conservées")
        publish(unique)
        return
    unique = {}
    for index, region in enumerate(REGIONS, 1):
        print(f"=== {index}/{len(REGIONS)} {region} ===", flush=True)
        unique.update(collect_region(region))
    publish(unique)

if __name__ == "__main__":
    main()
