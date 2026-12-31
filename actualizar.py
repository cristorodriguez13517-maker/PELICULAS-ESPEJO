import base64
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

import requests
from io import BytesIO
from PIL import Image

# ============================================================
# CONFIGURACIÓN SHARKTV
# ============================================================

YOUTUBE_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
TMDB_KEY = os.environ.get("TMDB_API_KEY", "").strip()

PLAYLIST_ID = "PLaQN5GT3v1ko"

YOUTUBE_URL = "https://www.googleapis.com/youtube/v3/playlistItems"
TMDB_SEARCH_URL = "https://api.themoviedb.org/3/search/movie"
TMDB_MOVIE_URL = "https://api.themoviedb.org/3/movie"
IMAGE_BASE = "https://image.tmdb.org/t/p/"
CATALOG_FILE = "peliculas.json"

RETRY_NOT_FOUND_HOURS = 12
MATCHER_VERSION = 4

session = requests.Session()


# ============================================================
# PETICIONES HTTP
# ============================================================

def api_get(url, params):
    response = session.get(url, params=params, timeout=30)
    response.raise_for_status()
    return response.json()


# ============================================================
# CARGAR CATÁLOGO ANTERIOR
# ============================================================

def load_previous_catalog():
    if not os.path.exists(CATALOG_FILE):
        return []

    try:
        with open(CATALOG_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(
            f"No se puede leer {CATALOG_FILE}: {error}. "
            "No se modificará el catálogo."
        )

    if not isinstance(data, list):
        raise SystemExit(
            "peliculas.json debe contener una lista JSON. "
            "No se modificará el catálogo."
        )

    # Conservar también las fichas creadas manualmente sin youtube_id.
    return [item for item in data if isinstance(item, dict)]


# ============================================================
# LEER TODOS LOS VÍDEOS DE YOUTUBE
# ============================================================

def get_youtube_videos():
    videos = []
    page_token = None
    seen_ids = set()

    while True:
        params = {
            "part": "snippet,contentDetails",
            "playlistId": PLAYLIST_ID,
            "maxResults": 50,
            "key": YOUTUBE_KEY,
        }

        if page_token:
            params["pageToken"] = page_token

        data = api_get(YOUTUBE_URL, params)

        for item in data.get("items", []):
            snippet = item.get("snippet", {})
            resource = snippet.get("resourceId", {})
            video_id = resource.get("videoId")
            title = (snippet.get("title") or "").strip()

            if not video_id or video_id in seen_ids:
                continue

            if title.lower() in {
                "private video",
                "deleted video",
                "vídeo privado",
                "video privado",
                "vídeo eliminado",
                "video eliminado",
            }:
                continue

            seen_ids.add(video_id)

            videos.append({
                "youtube_id": video_id,
                "youtube_title": title,
                "description": snippet.get("description", ""),
                "published_at": snippet.get("publishedAt", ""),
                # Posición real dentro de la playlist (empieza en 0).
                "playlist_position": int(snippet.get("position", len(videos))),
            })

        page_token = data.get("nextPageToken")

        if not page_token:
            break

    # No depender del orden accidental de la respuesta/paginación:
    # ordenar explícitamente por la posición de la playlist.
    videos.sort(key=lambda item: item["playlist_position"])
    return videos


# ============================================================
# LIMPIEZA DE TÍTULOS Y DETECCIÓN DE CALIDAD
# ============================================================

def clean_title(title):
    title = re.sub(
        r"\b(tráiler oficial|trailer oficial|official trailer|"
        r"trailer|película completa|pelicula completa|full movie)\b",
        " ",
        title,
        flags=re.IGNORECASE,
    )

    title = re.sub(
        r"\b(4k|2160p|1080p|720p|uhd|fhd|full hd|hd)\b",
        " ",
        title,
        flags=re.IGNORECASE,
    )

    title = re.sub(
        r"\[[^\]]*(documental|serie|pel[ií]cula|4k|fhd|hd|1080p|720p)[^\]]*\]",
        " ",
        title,
        flags=re.IGNORECASE,
    )

    title = re.sub(
        r"\b(documental|calidad 4k|calidad fhd)\b",
        " ",
        title,
        flags=re.IGNORECASE,
    )

    return re.sub(r"\s+", " ", title).strip(" -|")


def normalize(text):
    """Normaliza títulos conservando alfabetos no latinos."""

    text = (text or "").lower().strip()
    text = unicodedata.normalize("NFKD", text)

    text = "".join(
        char for char in text
        if not unicodedata.combining(char)
    )

    text = re.sub(r"\b(19\d{2}|20\d{2})\b", " ", text)

    text = " ".join(
        "".join(
            char if (char.isalnum() or char.isspace()) else " "
            for char in text
        ).split()
    )

    return text


def detect_quality(title, description):
    text = f"{title} {description}".lower()

    if re.search(r"\b(4k|2160p|uhd)\b", text):
        return "4K"

    if re.search(r"\b(fhd|1080p|full hd)\b", text):
        return "FHD"

    if re.search(r"\b(hd|720p)\b", text):
        return "HD"

    return ""


# ============================================================
# BUSCAR LA PELÍCULA EN TMDB
# ============================================================

def find_tmdb_movie(youtube_title):
    """Busca títulos traducidos y originales, con o sin año."""

    original = clean_title(youtube_title)

    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", original)
    year = year_match.group(1) if year_match else None

    without_year = re.sub(
        r"\b(19\d{2}|20\d{2})\b",
        " ",
        original,
    )

    parenthetical = re.findall(r"\(([^()]*)\)", without_year)

    spanish_title = re.sub(
        r"\([^()]*\)",
        " ",
        without_year,
    )

    spanish_title = re.sub(
        r"\s+",
        " ",
        spanish_title,
    ).strip(" -|,;")

    title_variants = []

    if spanish_title:
        title_variants.append(spanish_title)

    for group in parenthetical:
        for part in re.split(r"[;|]", group):
            part = re.sub(
                r"\b(19\d{2}|20\d{2})\b",
                " ",
                part,
            )

            part = re.sub(
                r"\s+",
                " ",
                part,
            ).strip(" -|,;")

            if part:
                title_variants.append(part)

    if not title_variants:
        title_variants.append(without_year.strip())

    unique_variants = []
    seen = set()

    for variant in title_variants:
        key = normalize(variant)

        if key and key not in seen:
            seen.add(key)
            unique_variants.append(variant)

    candidates = {}

    for query in unique_variants:
        for language in ("es-ES", "en-US"):
            for use_year in (True, False):
                params = {
                    "api_key": TMDB_KEY,
                    "language": language,
                    "query": query,
                    "include_adult": "false",
                    "page": 1,
                }

                if year and use_year:
                    params["year"] = year

                data = api_get(TMDB_SEARCH_URL, params)

                for movie in data.get("results", []):
                    movie_id = movie.get("id")

                    if movie_id:
                        candidates[movie_id] = movie

                time.sleep(0.1)

    best_movie = None
    best_score = -1

    wanted_names = [
        normalize(variant)
        for variant in unique_variants
        if normalize(variant)
    ]

    for movie in candidates.values():
        names = [
            normalize(movie.get("title", "")),
            normalize(movie.get("original_title", "")),
        ]

        name_score = max(
            (
                SequenceMatcher(None, wanted, name).ratio()
                for wanted in wanted_names
                for name in names
                if wanted and name
            ),
            default=0,
        )

        score = name_score

        release_date = movie.get("release_date", "")

        if year and release_date.startswith(year):
            score += 0.15

        if any(
            wanted and wanted in names
            for wanted in wanted_names
        ):
            score += 0.20

        if score > best_score:
            best_score = score
            best_movie = movie

    if not best_movie or best_score < 0.68:
        print(
            f"TMDB: no se encontró coincidencia fiable para "
            f"{youtube_title!r}. "
            f"Consultas: {unique_variants!r}; año={year!r}"
        )
        return None

    print(
        f"TMDB: {youtube_title!r} -> "
        f"{best_movie.get('title')!r} "
        f"(original: {best_movie.get('original_title')!r}, "
        f"año TMDB: {best_movie.get('release_date', '')[:4]}, "
        f"puntuación: {best_score:.2f})"
    )

    return best_movie


# ============================================================
# DETALLES, CLASIFICACIÓN Y LOGO
# ============================================================

def get_movie_details(movie_id):
    return api_get(
        f"{TMDB_MOVIE_URL}/{movie_id}",
        {
            "api_key": TMDB_KEY,
            "language": "es-ES",
        },
    )


def format_age_rating(rating):
    """Convierte 18 en 18+, 16 en 16+, etc."""

    rating = str(rating or "").strip()

    if rating.isdigit():
        return f"{rating}+"

    return rating


def get_spain_age_rating(movie_id):
    try:
        data = api_get(
            f"{TMDB_MOVIE_URL}/{movie_id}/release_dates",
            {"api_key": TMDB_KEY, "include_image_language": "es,en,null"},
        )

        for country in data.get("results", []):
            if country.get("iso_3166_1") != "ES":
                continue

            for release in country.get("release_dates", []):
                rating = (
                    release.get("certification") or ""
                ).strip()

                if rating:
                    return format_age_rating(rating)

    except requests.RequestException as error:
        print(
            "No se pudo consultar la clasificación por edades: "
            f"{error}"
        )

    return ""


from io import BytesIO
from PIL import Image


def clasificar_logo_tmdb(logo):
    """Clasifica un logo; si no se puede comprobar, se descarta por seguridad."""
    try:
        url = IMAGE_BASE + "w185" + logo["file_path"]
        respuesta = requests.get(url, timeout=12)
        respuesta.raise_for_status()
        imagen_logo = Image.open(BytesIO(respuesta.content)).convert("RGBA")
        imagen_logo.thumbnail((64, 64))
        visibles = [p for p in imagen_logo.getdata() if p[3] > 32]
        if not visibles:
            return False, 0
        coloreados = sum(
            1 for r, g, b, a in visibles
            if max(r, g, b) - min(r, g, b) > 22
        )
        luminosidad = sum(
            0.2126*r + 0.7152*g + 0.0722*b
            for r, g, b, a in visibles
        ) / len(visibles)
        tiene_color = (coloreados / len(visibles)) >= 0.02
        return tiene_color, luminosidad
    except Exception:
        # Nunca tratar un logo no analizado como si fuera de color.
        return False, 0


def crear_logo_blanco_tmdb(logo, base_imagen):
    """Convierte a blanco un logo oscuro conservando íntegra su transparencia."""
    url = base_imagen + "w780" + logo["file_path"]
    try:
        respuesta = requests.get(url, timeout=15)
        respuesta.raise_for_status()
        original = Image.open(BytesIO(respuesta.content)).convert("RGBA")
        blanco = Image.new("RGBA", original.size, (255, 255, 255, 0))
        blanco.putalpha(original.getchannel("A"))
        salida = BytesIO()
        blanco.save(salida, format="PNG")
        return "data:image/png;base64," + base64.b64encode(salida.getvalue()).decode("ascii")
    except Exception as error:
        print(f"No se pudo convertir el logo oscuro a blanco: {error}")
        # Nunca devolver el archivo negro/gris: reintentar para evitar guardar un logo incorrecto.
        raise RuntimeError("No se pudo generar la versión blanca del logo de TMDB") from error


def elegir_logo_tmdb(logos, idioma_original=None):
    """Elige primero español; después el idioma original. Dentro de cada idioma prioriza color."""
    original = str(idioma_original or "").strip().lower()
    candidatos = []
    for logo in logos:
        if not logo.get("file_path"):
            continue
        codigo = str(logo.get("iso_639_1") or "").replace("_", "-").lower()
        # TMDB etiqueta los logos por idioma ISO 639-1 (por ejemplo, "es"),
        # no por región. Por eso "es" representa la prioridad de español de España;
        # "es-MX" queda como alternativa secundaria si aparece en los metadatos.
        if codigo in ("es", "es-es"):
            prioridad_idioma = 0
        elif codigo == "es-mx":
            prioridad_idioma = 1
        elif original and codigo == original:
            prioridad_idioma = 2
        elif codigo == "en":
            prioridad_idioma = 3
        elif not codigo:
            prioridad_idioma = 4
        else:
            prioridad_idioma = 5
        tiene_color, luminosidad = clasificar_logo_tmdb(logo)
        clave = (
            prioridad_idioma,
            0 if tiene_color else 1,
            -(logo.get("vote_average") or 0),
            -(logo.get("width") or 0),
        )
        candidatos.append((clave, dict(logo), tiene_color, luminosidad))

    if not candidatos:
        return None

    candidatos.sort(key=lambda item: item[0])
    _, elegido, tiene_color, luminosidad = candidatos[0]
    if not tiene_color and luminosidad < 128:
        elegido["_logo_url"] = crear_logo_blanco_tmdb(elegido, IMAGE_BASE)
    else:
        elegido["_logo_url"] = IMAGE_BASE + "w780" + elegido["file_path"]
    return elegido

def get_movie_logo(movie_id):
    try:
        detalles = api_get(
            f"{TMDB_MOVIE_URL}/{movie_id}",
            {"api_key": TMDB_KEY},
        )
        idioma_original = detalles.get("original_language")
        idiomas = ["es"]
        if idioma_original and idioma_original not in idiomas:
            idiomas.append(idioma_original)
        if "en" not in idiomas:
            idiomas.append("en")
        idiomas.append("null")
        data = api_get(
            f"{TMDB_MOVIE_URL}/{movie_id}/images",
            {"api_key": TMDB_KEY, "include_image_language": ",".join(idiomas)},
        )
    except requests.RequestException as error:
        print(f"No se pudo consultar el logo de TMDB: {error}")
        return None

    elegido = elegir_logo_tmdb(data.get("logos", []), idioma_original)
    if not elegido:
        return None
    return elegido.get("_logo_url") or IMAGE_BASE + "w780" + elegido["file_path"]


# ============================================================
# PROCESAR UNA PELÍCULA
# ============================================================

def process_video(video):
    video_id = video["youtube_id"]
    youtube_title = video["youtube_title"]

    entry = {
        **video,
        "matcher_version": MATCHER_VERSION,
        "title": clean_title(youtube_title) or youtube_title,
        "tmdb_id": None,
        "poster": None,
        "logo": None,
        "backdrop": None,
        "overview": "",
        "release_date": "",
        "runtime": None,
        "genres": [],
        "quality": detect_quality(
            youtube_title,
            video.get("description", ""),
        ),
        "age_rating": "",
        "match_status": "pendiente",
        "youtube_url": (
            f"https://www.youtube.com/watch?v={video_id}"
        ),
    }

    try:
        movie = find_tmdb_movie(youtube_title)

        if not movie:
            entry["match_status"] = "no_encontrada"
            return entry

        movie_id = movie["id"]
        details = get_movie_details(movie_id)

        poster_path = (
            details.get("poster_path")
            or movie.get("poster_path")
        )

        backdrop_path = (
            details.get("backdrop_path")
            or movie.get("backdrop_path")
        )

        entry.update({
            "title": (
                details.get("title")
                or movie.get("title")
                or youtube_title
            ),
            "tmdb_id": movie_id,
            "poster": (
                IMAGE_BASE + "w780" + poster_path
                if poster_path else None
            ),
            "backdrop": (
                IMAGE_BASE + "original" + backdrop_path
                if backdrop_path else None
            ),
            "overview": details.get("overview", ""),
            "release_date": (
                details.get("release_date")
                or movie.get("release_date", "")
            ),
            "runtime": details.get("runtime"),
            "genres": [
                genre["name"]
                for genre in details.get("genres", [])
                if genre.get("name")
            ],
            "age_rating": get_spain_age_rating(movie_id),
            "match_status": "encontrada",
        })

        entry["logo"] = get_movie_logo(movie_id)

    except requests.RequestException as error:
        print(
            f"Error de API al procesar {youtube_title!r}: {error}"
        )
        entry["match_status"] = "error_api"

    return entry


# ============================================================
# SINCRONIZAR Y GUARDAR EL CATÁLOGO
# ============================================================

def main():
    if not YOUTUBE_KEY:
        raise SystemExit(
            "Falta el secreto YOUTUBE_API_KEY en GitHub."
        )

    if not TMDB_KEY:
        raise SystemExit(
            "Falta el secreto TMDB_API_KEY en GitHub."
        )

    if not PLAYLIST_ID or PLAYLIST_ID.startswith("PEGA_AQUI"):
        raise SystemExit(
            "Configura el ID completo de tu lista de YouTube."
        )

    previous = load_previous_catalog()

    old_by_id = {}
    for item in previous:
        primary_id = str(item.get("youtube_id") or "").strip()
        if primary_id:
            old_by_id[primary_id] = item
        for source in (item.get("youtube_sources") or []):
            if isinstance(source, dict) and source.get("youtube_id"):
                old_by_id[str(source["youtube_id"]).strip()] = item

    # Partir del catálogo anterior para no eliminar fichas manuales o ausentes
    # de la lista actual de YouTube.
    catalog = [dict(item) for item in previous]
    index_by_youtube_id = {}
    for index, item in enumerate(catalog):
        primary_id = str(item.get("youtube_id") or "").strip()
        if primary_id:
            index_by_youtube_id[primary_id] = index
        for source in (item.get("youtube_sources") or []):
            if isinstance(source, dict) and source.get("youtube_id"):
                index_by_youtube_id[str(source["youtube_id"]).strip()] = index

    def add_youtube_source(target, video):
        video_id = str(video.get("youtube_id") or "").strip()
        if not video_id:
            return
        sources = target.get("youtube_sources")
        if not isinstance(sources, list):
            sources = []
        # Migrar la URL anterior al array de fuentes sin perderla.
        old_id = str(target.get("youtube_id") or "").strip()
        old_url = str(
            target.get("youtube_url_manual")
            or target.get("youtube_url")
            or (f"https://www.youtube.com/watch?v={old_id}" if old_id else "")
        ).strip()
        if old_url and not any(
            isinstance(item, dict) and item.get("url") == old_url
            for item in sources
        ):
            sources.insert(0, {
                "youtube_id": old_id,
                "title": target.get("youtube_title") or target.get("title") or "",
                "url": old_url,
            })
        new_url = f"https://www.youtube.com/watch?v={video_id}"
        if not any(
            isinstance(item, dict) and (
                item.get("youtube_id") == video_id or item.get("url") == new_url
            )
            for item in sources
        ):
            sources.append({
                "youtube_id": video_id,
                "title": video.get("youtube_title") or "",
                "url": new_url,
            })
        target["youtube_sources"] = sources

    # Si falla YouTube, no se modifica el JSON.
    youtube_videos = get_youtube_videos()
    if not youtube_videos and previous:
        raise SystemExit(
            "YouTube ha devuelto una lista vacía. "
            "No se modificará el catálogo para evitar un borrado accidental."
        )

    print(f"Vídeos encontrados en YouTube: {len(youtube_videos)}")

    for video in youtube_videos:
        video_id = video["youtube_id"]
        old_entry = old_by_id.get(video_id)

        if old_entry:
            old_status = old_entry.get("match_status", "")
            old_title = old_entry.get("youtube_title", "")
            title_changed = old_title != video.get("youtube_title", "")
            retry_at = old_entry.get("next_retry_at", "")
            now = datetime.now(timezone.utc)
            retry_due = True
            if retry_at:
                try:
                    retry_due = now >= datetime.fromisoformat(retry_at.replace("Z", "+00:00"))
                except ValueError:
                    retry_due = True
            matcher_changed = old_entry.get("matcher_version", 0) != MATCHER_VERSION
            should_skip = (
                (old_status == "encontrada" and old_entry.get("logo_selection_version") == 3)
                or (
                    old_status == "no_encontrada"
                    and not title_changed
                    and not retry_due
                    and not matcher_changed
                )
            )
            if should_skip:
                # No sobrescribir datos de la ficha: solo refrescar los
                # metadatos técnicos del vídeo y mantener todas las ediciones.
                merged = dict(old_entry)
                merged["youtube_title"] = video.get("youtube_title") or merged.get("youtube_title", "")
                merged["description"] = video.get("description") or merged.get("description", "")
                merged["youtube_id"] = old_entry.get("youtube_id") or video_id
                merged["youtube_url"] = (
                    old_entry.get("youtube_url_manual")
                    or old_entry.get("youtube_url")
                    or f"https://www.youtube.com/watch?v={video_id}"
                )
                add_youtube_source(merged, video)
                catalog[index_by_youtube_id[video_id]] = merged
                continue

        print(f"Procesando: {video['youtube_title']}")
        entry = process_video(video)
        entry["logo_selection_version"] = 3

        if entry.get("match_status") == "no_encontrada":
            now = datetime.now(timezone.utc)
            entry["last_tmdb_attempt"] = now.isoformat(timespec="seconds")
            entry["next_retry_at"] = (
                now + timedelta(hours=RETRY_NOT_FOUND_HOURS)
            ).isoformat(timespec="seconds")
        elif entry.get("match_status") == "encontrada":
            entry.pop("next_retry_at", None)
            entry["last_tmdb_attempt"] = (
                datetime.now(timezone.utc).isoformat(timespec="seconds")
            )

        if old_entry:
            # La ficha existente es la fuente de verdad: no sustituir sus
            # títulos, imágenes, sinopsis, valoración, magnets, calidades ni
            # campos añadidos desde el formulario. Solo sumar la URL de YouTube.
            merged = dict(old_entry)
            merged["youtube_title"] = video.get("youtube_title") or merged.get("youtube_title", "")
            merged["description"] = video.get("description") or merged.get("description", "")
            merged["youtube_id"] = old_entry.get("youtube_id") or video_id
            merged["youtube_url"] = (
                old_entry.get("youtube_url_manual")
                or old_entry.get("youtube_url")
                or entry.get("youtube_url")
                or f"https://www.youtube.com/watch?v={video_id}"
            )
            add_youtube_source(merged, video)
            catalog[index_by_youtube_id[video_id]] = merged
            continue

        # Una nueva URL que TMDB identifica como la misma película se agrega
        # a la carátula existente, no crea una ficha duplicada.
        matched_index = None
        tmdb_id = entry.get("tmdb_id")
        if tmdb_id:
            for index, existing in enumerate(catalog):
                if str(existing.get("tmdb_id") or "") == str(tmdb_id):
                    matched_index = index
                    break
        if matched_index is not None:
            existing = dict(catalog[matched_index])
            add_youtube_source(existing, video)
            catalog[matched_index] = existing
            print(f"URL de YouTube añadida a ficha existente: {existing.get('title') or tmdb_id}")
        else:
            add_youtube_source(entry, video)
            index_by_youtube_id[video_id] = len(catalog)
            catalog.append(entry)

        time.sleep(0.2)

    # ============================================================
    # NORMALIZAR LAS EDADES
    # ============================================================

    for item in catalog:
        if item.get("age_rating_manual"):
            item["age_rating_manual"] = format_age_rating(
                item["age_rating_manual"]
            )

            item["age_rating"] = item["age_rating_manual"]

        elif item.get("age_rating"):
            item["age_rating"] = format_age_rating(
                item["age_rating"]
            )

    # ============================================================
    # ACTUALIZAR VALORACIONES TMDB EN TODAS LAS FICHAS
    # Guardar vote_average en el JSON para que el banner pueda
    # mostrar la estrella sin depender de consultas desde cada TV.
    # Se conservan todos los demás campos de cada película.
    # ============================================================

    ratings_updated = 0
    ratings_failed = 0
    for ficha in catalog:
        if not isinstance(ficha, dict):
            continue
        tmdb_id = ficha.get("tmdb_id")
        if not tmdb_id:
            continue
        try:
            details = api_get(
                f"{TMDB_MOVIE_URL}/{tmdb_id}",
                {"api_key": TMDB_KEY, "language": "es-ES"},
            )
            rating = details.get("vote_average")
            if rating is not None and float(rating) > 0:
                ficha["vote_average"] = float(rating)
                ratings_updated += 1
        except (requests.RequestException, TypeError, ValueError) as error:
            ratings_failed += 1
            print(f"No se pudo actualizar la valoración TMDB de {tmdb_id}: {error}")
        time.sleep(0.25)

    print(
        f"Valoraciones TMDB actualizadas: {ratings_updated}; "
        f"consultas fallidas/sin nota: {ratings_failed}"
    )

    # ============================================================
    # Revalidar los logos de TMDB en cada actualización del catálogo.
    # Se conserva únicamente un logo manual o una selección válida (color/blanco).
    for ficha in catalog:
        if not isinstance(ficha, dict):
            continue
        # No reemplazar un logo que ya exista: puede haber sido elegido
        # manualmente desde el formulario o editando peliculas.json.
        if ficha.get("logo_manual") or ficha.get("logo"):
            continue
        tmdb_id = ficha.get("tmdb_id")
        if tmdb_id:
            ficha["logo"] = get_movie_logo(tmdb_id) or ficha.get("logo") or ""

    # GUARDAR EL CATÁLOGO DE FORMA SEGURA
    # ============================================================

    temp_file = CATALOG_FILE + ".tmp"

    with open(temp_file, "w", encoding="utf-8") as file:
        json.dump(
            catalog,
            file,
            ensure_ascii=False,
            indent=2,
        )

    os.replace(temp_file, CATALOG_FILE)

    print("======================================")
    print(f"Películas guardadas: {len(catalog)}")
    print(f"Archivo actualizado: {CATALOG_FILE}")
    print("======================================")


if __name__ == "__main__":
    main()
