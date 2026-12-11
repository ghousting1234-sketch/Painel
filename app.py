from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

ROOT = Path(__file__).resolve().parent
DB_PATH = os.getenv("MYSTRIX_DB_PATH", "/data/mystrix.sqlite3")
COACH_PASSWORD = os.getenv("COACH_PASSWORD", "")
SESSION_SECONDS = 12 * 60 * 60
MAX_IMAGE_BYTES = 5 * 1024 * 1024
LOGIN_FAILURE_LIMIT = 5
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_FAILURES: dict[str, list[float]] = {}
POSITIONS = {"Goleiro", "Defensor", "Meio-campo", "Atacante"}
FORMATIONS = {"4-3-3", "4-4-2", "3-5-2", "4-2-3-1"}
MATCH_STATUSES = {"scheduled", "completed", "cancelled"}
CARD_TYPES = {"Classic", "Rare", "Elite", "Legend"}
PLAYER_STATUSES = {"active", "reserve", "inactive"}
TROPHY_PLACEMENTS = {"champion", "runner_up", "third", "participation", "other"}


def login_attempt_key(request: web.Request) -> str:
    # Railway fornece o IP remoto da conexão ao processo; não confiamos em
    # X-Forwarded-For enviado pelo próprio cliente.
    return request.remote or "unknown"


def check_login_rate_limit(request: web.Request) -> str:
    key = login_attempt_key(request)
    now = time.monotonic()
    recent = [
        attempt for attempt in LOGIN_FAILURES.get(key, [])
        if now - attempt < LOGIN_WINDOW_SECONDS
    ]
    LOGIN_FAILURES[key] = recent
    if len(recent) >= LOGIN_FAILURE_LIMIT:
        retry_after = max(1, int(LOGIN_WINDOW_SECONDS - (now - recent[0])))
        raise web.HTTPTooManyRequests(
            text="Muitas tentativas de acesso. Aguarde alguns minutos e tente novamente.",
            headers={"Retry-After": str(retry_after)},
        )
    return key


def record_login_failure(key: str) -> None:
    LOGIN_FAILURES.setdefault(key, []).append(time.monotonic())


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def database():
    path = Path(DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=20000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def initialize_database() -> None:
    with database() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                display_name TEXT NOT NULL,
                roblox_username TEXT NOT NULL,
                discord_handle TEXT NOT NULL,
                primary_position TEXT NOT NULL,
                secondary_position TEXT NOT NULL DEFAULT '',
                preferred_foot TEXT NOT NULL,
                preferred_number INTEGER,
                experience TEXT NOT NULL,
                availability TEXT NOT NULL,
                motivation TEXT NOT NULL,
                card_data BLOB NOT NULL,
                card_mime TEXT NOT NULL,
                skin_data BLOB NOT NULL,
                skin_mime TEXT NOT NULL,
                review_note TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_applications_status
                ON applications(status, created_at);

            CREATE TABLE IF NOT EXISTS players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                application_id INTEGER UNIQUE,
                display_name TEXT NOT NULL,
                roblox_username TEXT NOT NULL,
                primary_position TEXT NOT NULL,
                secondary_position TEXT NOT NULL DEFAULT '',
                preferred_foot TEXT NOT NULL DEFAULT '',
                shirt_number INTEGER,
                ovr INTEGER,
                status TEXT NOT NULL DEFAULT 'active',
                skin_data BLOB NOT NULL,
                skin_mime TEXT NOT NULL,
                x REAL NOT NULL DEFAULT 50,
                y REAL NOT NULL DEFAULT 50,
                joined_at TEXT NOT NULL,
                FOREIGN KEY(application_id) REFERENCES applications(id)
            );

            CREATE INDEX IF NOT EXISTS idx_players_status
                ON players(status, primary_position);

            CREATE TABLE IF NOT EXISTS tactics (
                id INTEGER PRIMARY KEY CHECK(id=1),
                formation TEXT NOT NULL DEFAULT '4-3-3',
                is_live INTEGER NOT NULL DEFAULT 0,
                annotations TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS coach_sessions (
                token_hash TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                opponent_name TEXT NOT NULL,
                opponent_image BLOB,
                opponent_image_mime TEXT NOT NULL DEFAULT '',
                match_date TEXT NOT NULL DEFAULT '',
                competition TEXT NOT NULL DEFAULT '',
                venue TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'scheduled',
                score_for INTEGER,
                score_against INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_matches_status_date
                ON matches(status, match_date);

            CREATE TABLE IF NOT EXISTS trophies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                competition TEXT NOT NULL DEFAULT '',
                season TEXT NOT NULL DEFAULT '',
                placement TEXT NOT NULL DEFAULT 'champion',
                description TEXT NOT NULL DEFAULT '',
                image_data BLOB,
                image_mime TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_trophies_season
                ON trophies(season, created_at);

            CREATE TABLE IF NOT EXISTS club_legends (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id INTEGER UNIQUE,
                display_name TEXT NOT NULL,
                primary_position TEXT NOT NULL,
                card_type TEXT NOT NULL DEFAULT 'Classic',
                ovr INTEGER,
                goals INTEGER NOT NULL DEFAULT 0,
                assists INTEGER NOT NULL DEFAULT 0,
                matches_played INTEGER NOT NULL DEFAULT 0,
                shirt_number INTEGER,
                inducted_season TEXT NOT NULL,
                legacy_title TEXT NOT NULL,
                achievements TEXT NOT NULL DEFAULT '',
                story TEXT NOT NULL DEFAULT '',
                image_data BLOB NOT NULL,
                image_mime TEXT NOT NULL,
                featured INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY(player_id) REFERENCES players(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_club_legends_featured
                ON club_legends(featured, inducted_season, id);

            CREATE TABLE IF NOT EXISTS competitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                season TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                UNIQUE(name, season)
            );
            CREATE TABLE IF NOT EXISTS match_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL,
                player_id INTEGER,
                event_type TEXT NOT NULL,
                minute INTEGER,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE,
                FOREIGN KEY(player_id) REFERENCES players(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS match_lineups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL,
                team TEXT NOT NULL,
                player_id INTEGER,
                player_name TEXT NOT NULL DEFAULT '',
                position TEXT NOT NULL DEFAULT '',
                starter INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE,
                FOREIGN KEY(player_id) REFERENCES players(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS tactic_strategies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                formation TEXT NOT NULL,
                positions_json TEXT NOT NULL DEFAULT '[]',
                annotations_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        tactic_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(tactics)").fetchall()
        }
        if "annotations" not in tactic_columns:
            conn.execute("ALTER TABLE tactics ADD COLUMN annotations TEXT NOT NULL DEFAULT '[]'")
        player_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(players)").fetchall()
        }
        for column, declaration in {
            "goals": "INTEGER NOT NULL DEFAULT 0",
            "assists": "INTEGER NOT NULL DEFAULT 0",
            "matches_played": "INTEGER NOT NULL DEFAULT 0",
            "card_type": "TEXT NOT NULL DEFAULT 'Classic'",
        }.items():
            if column not in player_columns:
                conn.execute(f"ALTER TABLE players ADD COLUMN {column} {declaration}")
        conn.execute(
            "INSERT OR IGNORE INTO tactics(id, formation, is_live, updated_at) VALUES(1, '4-3-3', 0, ?)",
            (utc_now(),),
        )


def json_response(payload: dict, status: int = 200) -> web.Response:
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})


def check_origin(request: web.Request) -> None:
    origin = request.headers.get("Origin")
    if not origin:
        return
    parsed = urlsplit(origin)
    forwarded_host = request.headers.get("X-Forwarded-Host", request.host).split(",")[0].strip()
    if parsed.netloc.casefold() != forwarded_host.casefold():
        raise web.HTTPForbidden(text="Origem não autorizada.")


async def read_json(request: web.Request) -> dict:
    try:
        data = await request.json()
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text="Envie um objeto JSON válido.")
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="Os dados enviados precisam ser um objeto.")
    return data


def safe_text(value: object, limit: int, field: str, required: bool = False) -> str:
    text = " ".join(str(value or "").split()).strip()
    if required and not text:
        raise web.HTTPBadRequest(text=f"Preencha o campo {field}.")
    if len(text) > limit:
        raise web.HTTPBadRequest(text=f"O campo {field} passou do limite de {limit} caracteres.")
    return text


def image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise web.HTTPBadRequest(text="Use uma imagem PNG, JPG ou WEBP válida.")


async def read_image(part, field_name: str) -> tuple[bytes, str]:
    if part is None or not part.filename:
        raise web.HTTPBadRequest(text=f"Envie a imagem: {field_name}.")
    data = await part.read(decode=False)
    if not data:
        raise web.HTTPBadRequest(text=f"A imagem {field_name} está vazia.")
    if len(data) > MAX_IMAGE_BYTES:
        raise web.HTTPRequestEntityTooLarge(
            max_size=MAX_IMAGE_BYTES, actual_size=len(data)
        )
    return data, image_mime(data)


def sha_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def require_coach(request: web.Request) -> None:
    token = request.cookies.get("mystrix_coach", "")
    if not token:
        raise web.HTTPUnauthorized(text="Entre no painel do técnico.")
    with database() as conn:
        row = conn.execute(
            "SELECT expires_at FROM coach_sessions WHERE token_hash=?",
            (sha_token(token),),
        ).fetchone()
        if not row or int(row["expires_at"]) < int(time.time()):
            if row:
                conn.execute("DELETE FROM coach_sessions WHERE token_hash=?", (sha_token(token),))
            raise web.HTTPUnauthorized(text="Sua sessão do técnico expirou. Entre novamente.")


def default_coordinates(position: str, order: int = 0) -> tuple[float, float]:
    patterns = {
        "Goleiro": [(50, 91)],
        "Defensor": [(20, 73), (40, 73), (60, 73), (80, 73)],
        "Meio-campo": [(25, 51), (50, 51), (75, 51), (38, 43), (62, 43)],
        "Atacante": [(25, 25), (50, 21), (75, 25), (39, 29), (61, 29)],
    }
    points = patterns.get(position, patterns["Meio-campo"])
    return points[order % len(points)]


def public_players(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT id,display_name,roblox_username,primary_position,secondary_position,
                  shirt_number,ovr,goals,assists,matches_played,card_type,x,y,joined_at
           FROM players WHERE status='active'
           ORDER BY COALESCE(shirt_number,999),display_name COLLATE NOCASE"""
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "club_id": f"MYX-{int(row['id']):06d}",
            "club": "Mystrix FC",
            "display_name": row["display_name"],
            "roblox_username": row["roblox_username"],
            "primary_position": row["primary_position"],
            "secondary_position": row["secondary_position"],
            "shirt_number": row["shirt_number"],
            "ovr": row["ovr"],
            "card_type": row["card_type"],
            "goals": int(row["goals"]),
            "assists": int(row["assists"]),
            "matches_played": int(row["matches_played"]),
            "joined_at": row["joined_at"],
            "x": float(row["x"]),
            "y": float(row["y"]),
            "skin_url": f"/media/player/{int(row['id'])}",
        }
        for row in rows
    ]


async def index_page(request: web.Request) -> web.StreamResponse:
    page = ROOT / "index.html"
    if not page.is_file():
        raise web.HTTPNotFound(text="Site Mystrix FC não encontrado.")
    headers = {"Cache-Control": "no-store"}
    if request.path == "/coach":
        headers["X-Robots-Tag"] = "noindex, nofollow"
    return web.FileResponse(page, headers=headers)


async def health(request: web.Request) -> web.Response:
    return json_response({"ok": True, "club": "Mystrix FC", "time": utc_now()})


def normalized_match_date(value: object) -> str:
    raw = safe_text(value, 32, "data da partida")
    if not raw:
        return ""
    try:
        if len(raw) == 10:
            return datetime.fromisoformat(raw).date().isoformat()
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.isoformat(timespec="minutes")
    except ValueError:
        raise web.HTTPBadRequest(text="Use uma data válida para a partida.")


def match_image_url(row: sqlite3.Row) -> str | None:
    return f"/media/opponent/{int(row['id'])}" if row["opponent_image"] is not None else None


def serialize_match(row: sqlite3.Row) -> dict:
    return {
        "id": int(row["id"]),
        "opponent_name": row["opponent_name"],
        "opponent_image_url": match_image_url(row),
        "match_date": row["match_date"],
        "competition": row["competition"],
        "venue": row["venue"],
        "status": row["status"],
        "score_for": row["score_for"],
        "score_against": row["score_against"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def public_matches(conn: sqlite3.Connection) -> dict:
    upcoming = conn.execute(
        """SELECT * FROM matches WHERE status='scheduled'
           ORDER BY CASE WHEN match_date='' THEN 1 ELSE 0 END,match_date ASC,id DESC
           LIMIT 12"""
    ).fetchall()
    recent = conn.execute(
        """SELECT * FROM matches WHERE status='completed'
           ORDER BY COALESCE(NULLIF(match_date,''),updated_at) DESC,id DESC
           LIMIT 12"""
    ).fetchall()
    return {
        "upcoming": [serialize_match(row) for row in upcoming],
        "recent": [serialize_match(row) for row in recent],
    }


async def coach_matches(request: web.Request) -> web.Response:
    await require_coach(request)
    with database() as conn:
        rows = conn.execute(
            """SELECT * FROM matches
               ORDER BY CASE status WHEN 'scheduled' THEN 0 WHEN 'completed' THEN 1 ELSE 2 END,
                        CASE WHEN match_date='' THEN 1 ELSE 0 END,
                        match_date ASC,id DESC"""
        ).fetchall()
    return json_response([serialize_match(row) for row in rows])


async def create_match(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    reader = await request.multipart()
    fields: dict[str, str] = {}
    opponent_image: tuple[bytes, str] | None = None
    async for part in reader:
        if part.name == "opponent_photo" and part.filename:
            opponent_image = await read_image(part, "escudo ou foto do adversário")
        else:
            fields[part.name] = (await part.text()).strip()

    opponent_name = safe_text(fields.get("opponent_name"), 80, "nome do adversário", True)
    match_date = normalized_match_date(fields.get("match_date", ""))
    competition = safe_text(fields.get("competition"), 80, "competição")
    venue = safe_text(fields.get("venue"), 100, "local da partida")
    status = safe_text(fields.get("status") or "scheduled", 20, "situação", True)
    if status not in {"scheduled", "completed"}:
        raise web.HTTPBadRequest(text="Escolha partida agendada ou finalizada.")

    score_for = None
    score_against = None
    if status == "completed":
        try:
            score_for = int(fields.get("score_for", ""))
            score_against = int(fields.get("score_against", ""))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Informe os dois números do placar da partida finalizada.")
        if not 0 <= score_for <= 99 or not 0 <= score_against <= 99:
            raise web.HTTPBadRequest(text="Cada lado do placar deve ficar entre 0 e 99.")

    image_data, image_content_type = opponent_image if opponent_image else (None, "")
    now = utc_now()
    with database() as conn:
        cursor = conn.execute(
            """INSERT INTO matches
               (opponent_name,opponent_image,opponent_image_mime,match_date,competition,
                venue,status,score_for,score_against,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                opponent_name,
                sqlite3.Binary(image_data) if image_data is not None else None,
                image_content_type,
                match_date, competition, venue, status, score_for, score_against, now, now,
            ),
        )
        match_id = int(cursor.lastrowid)
    return json_response({"id": match_id, "message": "Partida adicionada à Central de Partidas."}, status=201)


async def update_match(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    try:
        match_id = int(request.match_info["match_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Partida inválida.")
    data = await read_json(request)
    with database() as conn:
        row = conn.execute("SELECT * FROM matches WHERE id=?", (match_id,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="Partida não encontrada.")

        opponent_name = row["opponent_name"]
        match_date = row["match_date"]
        competition = row["competition"]
        venue = row["venue"]
        status = row["status"]
        score_for = row["score_for"]
        score_against = row["score_against"]

        if "opponent_name" in data:
            opponent_name = safe_text(data["opponent_name"], 80, "nome do adversário", True)
        if "match_date" in data:
            match_date = normalized_match_date(data["match_date"])
        if "competition" in data:
            competition = safe_text(data["competition"], 80, "competição")
        if "venue" in data:
            venue = safe_text(data["venue"], 100, "local da partida")
        if "status" in data:
            status = safe_text(data["status"], 20, "situação", True)
        if status not in MATCH_STATUSES:
            raise web.HTTPBadRequest(text="Situação da partida inválida.")

        if status == "completed":
            try:
                score_for = int(data.get("score_for", score_for))
                score_against = int(data.get("score_against", score_against))
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text="Informe o placar dos dois times para finalizar a partida.")
            if not 0 <= score_for <= 99 or not 0 <= score_against <= 99:
                raise web.HTTPBadRequest(text="Cada lado do placar deve ficar entre 0 e 99.")
        else:
            score_for = None
            score_against = None

        now = utc_now()
        conn.execute(
            """UPDATE matches SET opponent_name=?,match_date=?,competition=?,venue=?,
               status=?,score_for=?,score_against=?,updated_at=? WHERE id=?""",
            (opponent_name, match_date, competition, venue, status, score_for, score_against, now, match_id),
        )
    return json_response({"id": match_id, "message": "Partida atualizada com sucesso."})


async def delete_match(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    try:
        match_id = int(request.match_info["match_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Partida inválida.")
    with database() as conn:
        cursor = conn.execute("DELETE FROM matches WHERE id=?", (match_id,))
        if cursor.rowcount == 0:
            raise web.HTTPNotFound(text="Partida não encontrada.")
    return json_response({"id": match_id, "deleted": True})


async def opponent_image(request: web.Request) -> web.Response:
    try:
        match_id = int(request.match_info["match_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Partida inválida.")
    with database() as conn:
        row = conn.execute(
            "SELECT opponent_image,opponent_image_mime FROM matches WHERE id=?",
            (match_id,),
        ).fetchone()
    if not row or row["opponent_image"] is None:
        raise web.HTTPNotFound(text="Imagem do adversário não encontrada.")
    return web.Response(
        body=bytes(row["opponent_image"]),
        content_type=row["opponent_image_mime"],
        headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


def trophy_image_url(row: sqlite3.Row) -> str | None:
    return f"/media/trophy/{int(row['id'])}" if row["image_data"] is not None else None


def serialize_trophy(row: sqlite3.Row) -> dict:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "competition": row["competition"],
        "season": row["season"],
        "placement": row["placement"],
        "description": row["description"],
        "image_url": trophy_image_url(row),
        "created_at": row["created_at"],
    }


def public_trophies(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM trophies
           ORDER BY CASE placement WHEN 'champion' THEN 0 WHEN 'runner_up' THEN 1 ELSE 2 END,
                    season DESC,id DESC"""
    ).fetchall()
    return [serialize_trophy(row) for row in rows]


def legend_image_url(row: sqlite3.Row) -> str:
    return f"/media/legend/{int(row['id'])}"


def serialize_legend(row: sqlite3.Row, include_player_id: bool = False) -> dict:
    payload = {
        "id": int(row["id"]),
        "display_name": row["display_name"],
        "primary_position": row["primary_position"],
        "card_type": row["card_type"],
        "ovr": row["ovr"],
        "goals": int(row["goals"]),
        "assists": int(row["assists"]),
        "matches_played": int(row["matches_played"]),
        "shirt_number": row["shirt_number"],
        "inducted_season": row["inducted_season"],
        "legacy_title": row["legacy_title"],
        "achievements": row["achievements"],
        "story": row["story"],
        "image_url": legend_image_url(row),
        "featured": bool(row["featured"]),
        "created_at": row["created_at"],
    }
    if include_player_id:
        payload["player_id"] = int(row["player_id"]) if row["player_id"] is not None else None
    return payload


def public_legends(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM club_legends
           ORDER BY featured DESC,
                    CASE WHEN inducted_season GLOB '[0-9][0-9][0-9][0-9]'
                         THEN CAST(inducted_season AS INTEGER) ELSE 0 END DESC,
                    ovr DESC,goals DESC,matches_played DESC,id DESC"""
    ).fetchall()
    return [serialize_legend(row) for row in rows]


async def coach_legends(request: web.Request) -> web.Response:
    await require_coach(request)
    with database() as conn:
        rows = conn.execute(
            """SELECT * FROM club_legends
               ORDER BY featured DESC,inducted_season DESC,id DESC"""
        ).fetchall()
    return json_response([serialize_legend(row, include_player_id=True) for row in rows])


async def create_legend(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    data = await read_json(request)
    try:
        player_id = int(data.get("player_id"))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Selecione um atleta válido do Mystrix.")
    season = safe_text(data.get("inducted_season"), 24, "temporada de entrada", True)
    legacy_title = safe_text(data.get("legacy_title"), 80, "título da lenda", True)
    achievements = safe_text(data.get("achievements"), 280, "conquistas")
    story = safe_text(data.get("story"), 700, "história")
    featured = data.get("featured", False)
    if not isinstance(featured, bool):
        raise web.HTTPBadRequest(text="A opção de destaque precisa ser verdadeira ou falsa.")

    try:
        with database() as conn:
            player = conn.execute(
                """SELECT id,display_name,primary_position,card_type,ovr,goals,assists,
                          matches_played,shirt_number,skin_data,skin_mime
                   FROM players WHERE id=?""",
                (player_id,),
            ).fetchone()
            if not player:
                raise web.HTTPNotFound(text="Atleta não encontrado no cadastro do clube.")
            existing = conn.execute(
                "SELECT id FROM club_legends WHERE player_id=?",
                (player_id,),
            ).fetchone()
            if existing:
                raise web.HTTPConflict(text="Esse atleta já foi imortalizado no MYX LEGENDS.")
            if featured:
                conn.execute("UPDATE club_legends SET featured=0")
            cursor = conn.execute(
                """INSERT INTO club_legends
                   (player_id,display_name,primary_position,card_type,ovr,goals,assists,
                    matches_played,shirt_number,inducted_season,legacy_title,achievements,
                    story,image_data,image_mime,featured,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    player_id, player["display_name"], player["primary_position"],
                    player["card_type"] or "Classic", player["ovr"],
                    int(player["goals"]), int(player["assists"]), int(player["matches_played"]),
                    player["shirt_number"], season, legacy_title, achievements, story,
                    sqlite3.Binary(bytes(player["skin_data"])), player["skin_mime"],
                    1 if featured else 0, utc_now(),
                ),
            )
            legend_id = int(cursor.lastrowid)
    except sqlite3.IntegrityError:
        raise web.HTTPConflict(text="Esse atleta já possui uma homenagem no MYX LEGENDS.")
    return json_response({
        "id": legend_id,
        "message": "Atleta imortalizado no MYX LEGENDS. O registro histórico foi preservado.",
    }, status=201)


async def update_legend(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    try:
        legend_id = int(request.match_info["legend_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Registro de lenda inválido.")
    data = await read_json(request)
    updates: dict[str, object] = {}
    text_fields = {
        "inducted_season": (24, "temporada de entrada", True),
        "legacy_title": (80, "título da lenda", True),
        "achievements": (280, "conquistas", False),
        "story": (700, "história", False),
    }
    for field, (limit, label, required) in text_fields.items():
        if field in data:
            updates[field] = safe_text(data[field], limit, label, required)
    if "featured" in data:
        if not isinstance(data["featured"], bool):
            raise web.HTTPBadRequest(text="A opção de destaque precisa ser verdadeira ou falsa.")
        updates["featured"] = 1 if data["featured"] else 0
    if not updates:
        raise web.HTTPBadRequest(text="Nenhuma alteração informada.")
    with database() as conn:
        row = conn.execute("SELECT id FROM club_legends WHERE id=?", (legend_id,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="Lenda não encontrada.")
        if updates.get("featured") == 1:
            conn.execute("UPDATE club_legends SET featured=0")
        assignments = ",".join(f"{column}=?" for column in updates)
        conn.execute(
            f"UPDATE club_legends SET {assignments} WHERE id=?",
            (*updates.values(), legend_id),
        )
    return json_response({"id": legend_id, "updated": list(updates)})


async def delete_legend(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    try:
        legend_id = int(request.match_info["legend_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Registro de lenda inválido.")
    with database() as conn:
        cursor = conn.execute("DELETE FROM club_legends WHERE id=?", (legend_id,))
        if cursor.rowcount == 0:
            raise web.HTTPNotFound(text="Lenda não encontrada.")
    return json_response({"id": legend_id, "deleted": True})


async def legend_image(request: web.Request) -> web.Response:
    try:
        legend_id = int(request.match_info["legend_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Registro de lenda inválido.")
    with database() as conn:
        row = conn.execute(
            "SELECT image_data,image_mime FROM club_legends WHERE id=?",
            (legend_id,),
        ).fetchone()
    if not row or row["image_data"] is None:
        raise web.HTTPNotFound(text="Imagem da lenda não encontrada.")
    return web.Response(
        body=bytes(row["image_data"]),
        content_type=row["image_mime"],
        headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


async def coach_trophies(request: web.Request) -> web.Response:
    await require_coach(request)
    with database() as conn:
        rows = conn.execute(
            "SELECT * FROM trophies ORDER BY season DESC,id DESC"
        ).fetchall()
    return json_response([serialize_trophy(row) for row in rows])


async def create_trophy(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    reader = await request.multipart()
    fields: dict[str, str] = {}
    trophy_image: tuple[bytes, str] | None = None
    async for part in reader:
        if part.name == "trophy_photo" and part.filename:
            trophy_image = await read_image(part, "imagem do troféu")
        else:
            fields[part.name] = (await part.text()).strip()

    name = safe_text(fields.get("name"), 80, "nome do título", True)
    competition = safe_text(fields.get("competition"), 80, "competição")
    season = safe_text(fields.get("season"), 24, "temporada")
    placement = safe_text(fields.get("placement") or "champion", 24, "colocação", True)
    description = safe_text(fields.get("description"), 300, "descrição")
    if placement not in TROPHY_PLACEMENTS:
        raise web.HTTPBadRequest(text="Escolha uma colocação válida para o troféu.")
    image_data, image_content_type = trophy_image if trophy_image else (None, "")
    with database() as conn:
        cursor = conn.execute(
            """INSERT INTO trophies
               (name,competition,season,placement,description,image_data,image_mime,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                name, competition, season, placement, description,
                sqlite3.Binary(image_data) if image_data is not None else None,
                image_content_type, utc_now(),
            ),
        )
        trophy_id = int(cursor.lastrowid)
    return json_response({"id": trophy_id, "message": "Troféu adicionado à galeria do Mystrix."}, status=201)


async def update_trophy(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    try:
        trophy_id = int(request.match_info["trophy_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Troféu inválido.")
    data = await read_json(request)
    with database() as conn:
        row = conn.execute("SELECT * FROM trophies WHERE id=?", (trophy_id,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="Troféu não encontrado.")
        name = safe_text(data.get("name", row["name"]), 80, "nome do título", True)
        competition = safe_text(data.get("competition", row["competition"]), 80, "competição")
        season = safe_text(data.get("season", row["season"]), 24, "temporada")
        placement = safe_text(data.get("placement", row["placement"]), 24, "colocação", True)
        description = safe_text(data.get("description", row["description"]), 300, "descrição")
        if placement not in TROPHY_PLACEMENTS:
            raise web.HTTPBadRequest(text="Colocação inválida.")
        conn.execute(
            """UPDATE trophies SET name=?,competition=?,season=?,placement=?,description=?
               WHERE id=?""",
            (name, competition, season, placement, description, trophy_id),
        )
    return json_response({"id": trophy_id, "message": "Troféu atualizado."})


async def delete_trophy(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    try:
        trophy_id = int(request.match_info["trophy_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Troféu inválido.")
    with database() as conn:
        cursor = conn.execute("DELETE FROM trophies WHERE id=?", (trophy_id,))
        if cursor.rowcount == 0:
            raise web.HTTPNotFound(text="Troféu não encontrado.")
    return json_response({"id": trophy_id, "deleted": True})


async def trophy_image(request: web.Request) -> web.Response:
    try:
        trophy_id = int(request.match_info["trophy_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Troféu inválido.")
    with database() as conn:
        row = conn.execute(
            "SELECT image_data,image_mime FROM trophies WHERE id=?",
            (trophy_id,),
        ).fetchone()
    if not row or row["image_data"] is None:
        raise web.HTTPNotFound(text="Imagem do troféu não encontrada.")
    return web.Response(
        body=bytes(row["image_data"]),
        content_type=row["image_mime"],
        headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


def club_analytics(conn: sqlite3.Connection, players: list[dict]) -> dict:
    completed = conn.execute(
        """SELECT score_for,score_against FROM matches
           WHERE status='completed' AND score_for IS NOT NULL AND score_against IS NOT NULL"""
    ).fetchall()
    goals_for = sum(int(row["score_for"]) for row in completed)
    goals_against = sum(int(row["score_against"]) for row in completed)
    wins = sum(1 for row in completed if int(row["score_for"]) > int(row["score_against"]))
    draws = sum(1 for row in completed if int(row["score_for"]) == int(row["score_against"]))
    losses = len(completed) - wins - draws
    goals = sum(player["goals"] for player in players)
    assists = sum(player["assists"] for player in players)
    scorers = sorted(players, key=lambda player: (-player["goals"], -player["assists"], player["display_name"].casefold()))
    return {
        "matches_played": len(completed),
        "wins": wins,
        "draws": draws,
        "losses": losses,
        "goals_for": goals_for,
        "goals_against": goals_against,
        "player_goals": goals,
        "player_assists": assists,
        "top_scorers": [
            {"club_id": player["club_id"], "display_name": player["display_name"], "goals": player["goals"], "assists": player["assists"]}
            for player in scorers[:5] if player["goals"] > 0 or player["assists"] > 0
        ],
    }


async def public_state(request: web.Request) -> web.Response:
    with database() as conn:
        players = public_players(conn)
        tactics = conn.execute(
            "SELECT formation,is_live,updated_at FROM tactics WHERE id=1"
        ).fetchone()
        matches = public_matches(conn)
        trophies = public_trophies(conn)
        legends = public_legends(conn)
        analytics = club_analytics(conn, players)
        competition_rows = conn.execute("SELECT * FROM competitions WHERE status='active' ORDER BY season DESC,name").fetchall()
        completed_rows = conn.execute("SELECT * FROM matches WHERE status='completed'").fetchall()
        competitions = []
        for comp in competition_rows:
            table = {}
            for match in completed_rows:
                if (match["competition"] or "").casefold() != comp["name"].casefold():
                    continue
                home = table.setdefault("Mystrix FC", {"club":"Mystrix FC","played":0,"wins":0,"draws":0,"losses":0,"gf":0,"ga":0,"points":0})
                away = table.setdefault(match["opponent_name"], {"club":match["opponent_name"],"played":0,"wins":0,"draws":0,"losses":0,"gf":0,"ga":0,"points":0})
                sf, sa = int(match["score_for"] or 0), int(match["score_against"] or 0)
                for team,gf,ga in ((home,sf,sa),(away,sa,sf)):
                    team["played"] += 1; team["gf"] += gf; team["ga"] += ga
                    if gf>ga: team["wins"] += 1; team["points"] += 3
                    elif gf==ga: team["draws"] += 1; team["points"] += 1
                    else: team["losses"] += 1
            competitions.append({**dict(comp),"standings":sorted(table.values(),key=lambda x:(-x["points"],-(x["gf"]-x["ga"]),-x["gf"],x["club"].casefold()))})
    return json_response({
        "club": {
            "name": "Mystrix FC",
            "short_name": "MYX",
            "colors": ["#07111f", "#11c8f5", "#d7e3f2"],
        },
        "players": players,
        "tactics": {
            "formation": tactics["formation"] if tactics else "4-3-3",
            "is_live": bool(tactics["is_live"]) if tactics else False,
            "updated_at": tactics["updated_at"] if tactics else utc_now(),
        },
        "matches": matches,
        "trophies": trophies,
        "legends": legends,
        "competitions": competitions,
        "analytics": analytics,
        "stats": {
            "players": len(players),
            "upcoming_matches": len(matches["upcoming"]),
            "played_matches": len(matches["recent"]),
            "trophies": len(trophies),
            "legends": len(legends),
        },
    })


async def submit_application(request: web.Request) -> web.Response:
    check_origin(request)
    reader = await request.multipart()
    fields: dict[str, str] = {}
    uploads: dict[str, tuple[bytes, str]] = {}

    async for part in reader:
        if part.name in {"card_photo", "skin_photo"}:
            uploads[part.name] = await read_image(
                part,
                "foto da carta OVR" if part.name == "card_photo" else "print da skin no jogo",
            )
        else:
            fields[part.name] = (await part.text()).strip()

    display_name = safe_text(fields.get("display_name"), 40, "nick do jogador", True)
    roblox_username = safe_text(fields.get("roblox_username"), 40, "usuário Roblox", True)
    discord_handle = safe_text(fields.get("discord_handle"), 60, "contato Discord", True)
    primary_position = safe_text(fields.get("primary_position"), 30, "posição principal", True)
    secondary_position = safe_text(fields.get("secondary_position"), 30, "posição secundária")
    preferred_foot = safe_text(fields.get("preferred_foot"), 20, "pé preferido", True)
    experience = safe_text(fields.get("experience"), 500, "experiência")
    availability = safe_text(fields.get("availability"), 300, "disponibilidade", True)
    motivation = safe_text(fields.get("motivation"), 800, "apresentação", True)

    if primary_position not in POSITIONS:
        raise web.HTTPBadRequest(text="Escolha uma posição principal válida.")
    if secondary_position and secondary_position not in POSITIONS:
        raise web.HTTPBadRequest(text="Escolha uma posição secundária válida.")
    if preferred_foot not in {"Direito", "Esquerdo", "Ambidestro"}:
        raise web.HTTPBadRequest(text="Escolha o pé preferido.")
    if "card_photo" not in uploads or "skin_photo" not in uploads:
        raise web.HTTPBadRequest(text="A ficha precisa das duas imagens: carta OVR e skin no jogo.")

    try:
        preferred_number = int(fields.get("preferred_number") or 0)
    except ValueError:
        raise web.HTTPBadRequest(text="O número preferido precisa ser numérico.")
    if preferred_number and not 1 <= preferred_number <= 99:
        raise web.HTTPBadRequest(text="O número preferido precisa ficar entre 1 e 99.")

    with database() as conn:
        duplicate = conn.execute(
            """SELECT 1 FROM applications
               WHERE lower(roblox_username)=lower(?) AND status IN ('pending','approved')
               UNION SELECT 1 FROM players
               WHERE lower(roblox_username)=lower(?) AND status IN ('active','reserve')
               LIMIT 1""",
            (roblox_username, roblox_username),
        ).fetchone()
        if duplicate:
            raise web.HTTPConflict(text="Esse usuário Roblox já possui ficha enviada ou cadastro no elenco.")
        card_data, card_mime = uploads["card_photo"]
        skin_data, skin_mime = uploads["skin_photo"]
        cur = conn.execute(
            """INSERT INTO applications
               (created_at,status,display_name,roblox_username,discord_handle,
                primary_position,secondary_position,preferred_foot,preferred_number,
                experience,availability,motivation,card_data,card_mime,skin_data,skin_mime)
               VALUES(?, 'pending', ?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                utc_now(), display_name, roblox_username, discord_handle,
                primary_position, secondary_position, preferred_foot,
                preferred_number or None, experience, availability, motivation,
                sqlite3.Binary(card_data), card_mime, sqlite3.Binary(skin_data), skin_mime,
            ),
        )
        application_id = int(cur.lastrowid)
    return json_response({
        "submitted": True,
        "application_id": application_id,
        "protocol": "MYX-" + str(application_id).zfill(5),
        "message": "Ficha enviada. O técnico vai conferir sua carta e sua skin antes de decidir.",
    }, status=201)


async def coach_login(request: web.Request) -> web.Response:
    check_origin(request)
    if not COACH_PASSWORD:
        raise web.HTTPServiceUnavailable(text="O acesso do técnico ainda não foi configurado.")
    attempt_key = check_login_rate_limit(request)
    data = await read_json(request)
    password = str(data.get("password", ""))
    if not hmac.compare_digest(password, COACH_PASSWORD):
        record_login_failure(attempt_key)
        raise web.HTTPUnauthorized(text="Senha incorreta.")
    LOGIN_FAILURES.pop(attempt_key, None)
    token = secrets.token_urlsafe(40)
    expires_at = int(time.time()) + SESSION_SECONDS
    with database() as conn:
        conn.execute(
            "INSERT INTO coach_sessions(token_hash,expires_at,created_at) VALUES(?,?,?)",
            (sha_token(token), expires_at, utc_now()),
        )
    secure_cookie = request.secure or request.headers.get("X-Forwarded-Proto", "").casefold() == "https"
    response = json_response({"authenticated": True, "expires_at": expires_at})
    response.set_cookie(
        "mystrix_coach", token, max_age=SESSION_SECONDS, httponly=True,
        secure=secure_cookie, samesite="Strict", path="/",
    )
    return response


async def coach_logout(request: web.Request) -> web.Response:
    check_origin(request)
    token = request.cookies.get("mystrix_coach", "")
    if token:
        with database() as conn:
            conn.execute("DELETE FROM coach_sessions WHERE token_hash=?", (sha_token(token),))
    response = json_response({"logged_out": True})
    response.del_cookie("mystrix_coach", path="/")
    return response


async def coach_me(request: web.Request) -> web.Response:
    await require_coach(request)
    return json_response({"authenticated": True, "role": "coach"})


async def coach_applications(request: web.Request) -> web.Response:
    await require_coach(request)
    with database() as conn:
        rows = conn.execute(
            """SELECT id,created_at,display_name,roblox_username,discord_handle,
                      primary_position,secondary_position,preferred_foot,preferred_number,
                      experience,availability,motivation
               FROM applications WHERE status='pending'
               ORDER BY created_at ASC,id ASC LIMIT 100"""
        ).fetchall()
    return json_response([
        {
            "id": int(row["id"]),
            "protocol": "MYX-" + str(int(row["id"])).zfill(5),
            "created_at": row["created_at"],
            "display_name": row["display_name"],
            "roblox_username": row["roblox_username"],
            "discord_handle": row["discord_handle"],
            "primary_position": row["primary_position"],
            "secondary_position": row["secondary_position"],
            "preferred_foot": row["preferred_foot"],
            "preferred_number": row["preferred_number"],
            "experience": row["experience"],
            "availability": row["availability"],
            "motivation": row["motivation"],
            "card_url": f"/api/coach/applications/{int(row['id'])}/image/card",
            "skin_url": f"/api/coach/applications/{int(row['id'])}/image/skin",
        }
        for row in rows
    ])


async def application_image(request: web.Request) -> web.Response:
    await require_coach(request)
    try:
        application_id = int(request.match_info["application_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Ficha inválida.")
    kind = request.match_info["kind"]
    column = "card_data" if kind == "card" else "skin_data"
    mime_column = "card_mime" if kind == "card" else "skin_mime"
    if kind not in {"card", "skin"}:
        raise web.HTTPNotFound()
    with database() as conn:
        row = conn.execute(
            f"SELECT {column} AS data,{mime_column} AS mime FROM applications WHERE id=?",
            (application_id,),
        ).fetchone()
    if not row:
        raise web.HTTPNotFound(text="Imagem da ficha não encontrada.")
    return web.Response(
        body=bytes(row["data"]), content_type=row["mime"],
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


async def decide_application(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    try:
        application_id = int(request.match_info["application_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Ficha inválida.")
    data = await read_json(request)
    decision = str(data.get("decision", "")).casefold()
    if decision not in {"approved", "rejected"}:
        raise web.HTTPBadRequest(text="Escolha aprovar ou rejeitar.")
    review_note = safe_text(data.get("review_note"), 400, "observação")
    shirt_number = data.get("shirt_number")
    ovr = data.get("ovr")
    try:
        shirt_number = int(shirt_number) if shirt_number not in (None, "") else None
        ovr = int(ovr) if ovr not in (None, "") else None
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Número da camisa e OVR precisam ser números.")
    if shirt_number is not None and not 1 <= shirt_number <= 99:
        raise web.HTTPBadRequest(text="A camisa precisa ficar entre 1 e 99.")
    if ovr is not None and not 1 <= ovr <= 99:
        raise web.HTTPBadRequest(text="O OVR manual precisa ficar entre 1 e 99.")

    with database() as conn:
        row = conn.execute(
            "SELECT * FROM applications WHERE id=? AND status='pending'",
            (application_id,),
        ).fetchone()
        if not row:
            raise web.HTTPConflict(text="Essa ficha já foi analisada ou não existe.")
        if decision == "approved":
            count = conn.execute(
                "SELECT COUNT(*) FROM players WHERE status='active' AND primary_position=?",
                (row["primary_position"],),
            ).fetchone()[0]
            x, y = default_coordinates(row["primary_position"], int(count))
            conn.execute(
                """INSERT INTO players
                   (application_id,display_name,roblox_username,primary_position,
                    secondary_position,preferred_foot,shirt_number,ovr,status,
                    skin_data,skin_mime,x,y,joined_at)
                   VALUES(?,?,?,?,?,?,?,?, 'active',?,?,?,?,?)""",
                (
                    application_id, row["display_name"], row["roblox_username"],
                    row["primary_position"], row["secondary_position"], row["preferred_foot"],
                    shirt_number or row["preferred_number"], ovr,
                    sqlite3.Binary(row["skin_data"]), row["skin_mime"], x, y, utc_now(),
                ),
            )
        conn.execute(
            "UPDATE applications SET status=?,review_note=? WHERE id=? AND status='pending'",
            (decision, review_note, application_id),
        )
    return json_response({
        "id": application_id,
        "decision": decision,
        "message": "Atleta aprovado e adicionado ao elenco." if decision == "approved" else "Ficha recusada e arquivada.",
    })


async def coach_squad(request: web.Request) -> web.Response:
    await require_coach(request)
    with database() as conn:
        rows = conn.execute(
            """SELECT id,display_name,roblox_username,primary_position,secondary_position,
                      preferred_foot,shirt_number,ovr,goals,assists,matches_played,card_type,status,x,y
               FROM players
               ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'reserve' THEN 1 ELSE 2 END,
                        COALESCE(shirt_number,999),display_name COLLATE NOCASE"""
        ).fetchall()
    return json_response([
        {**dict(row), "id": int(row["id"]), "skin_url": f"/media/player/{int(row['id'])}"}
        for row in rows
    ])


async def update_player(request: web.Request) -> web.Response:
    await require_coach(request)
    check_origin(request)
    try:
        player_id = int(request.match_info["player_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Atleta inválido.")
    data = await read_json(request)
    updates: dict[str, object] = {}
    if "primary_position" in data:
        position = safe_text(data["primary_position"], 30, "posição", True)
        if position not in POSITIONS:
            raise web.HTTPBadRequest(text="Posição inválida.")
        updates["primary_position"] = position
    if "secondary_position" in data:
        position = safe_text(data["secondary_position"], 30, "posição secundária")
        if position and position not in POSITIONS:
            raise web.HTTPBadRequest(text="Posição secundária inválida.")
        updates["secondary_position"] = position
    if "shirt_number" in data:
        raw = data["shirt_number"]
        try:
            number = int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="O número da camisa precisa ser numérico.")
        if number is not None and not 1 <= number <= 99:
            raise web.HTTPBadRequest(text="Camisa inválida.")
        updates["shirt_number"] = number
    if "ovr" in data:
        raw = data["ovr"]
        try:
            rating = int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="O OVR precisa ser numérico.")
        if rating is not None and not 1 <= rating <= 99:
            raise web.HTTPBadRequest(text="OVR inválido.")
        updates["ovr"] = rating
    for field, label in (("goals", "gols"), ("assists", "assistências"), ("matches_played", "partidas")):
        if field in data:
            try:
                value = int(data[field])
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text=f"O número de {label} precisa ser inteiro.")
            if not 0 <= value <= 9999:
                raise web.HTTPBadRequest(text=f"O número de {label} precisa ficar entre 0 e 9999.")
            updates[field] = value
    if "card_type" in data:
        card_type = safe_text(data["card_type"], 20, "nível da carta", True)
        if card_type not in CARD_TYPES:
            raise web.HTTPBadRequest(text="Tipo de carta inválido.")
        updates["card_type"] = card_type
    if "status" in data:
        status = str(data["status"])
        if status not in PLAYER_STATUSES:
            raise web.HTTPBadRequest(text="Escolha Ativo, Reserva ou Inativo.")
        updates["status"] = status
    if not updates:
        raise web.HTTPBadRequest(text="Nenhuma alteração informada.")
    with database() as conn:
        row = conn.execute("SELECT id FROM players WHERE id=?", (player_id,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="Atleta não encontrado.")
        assignments = ",".join(f"{column}=?" for column in updates)
        conn.execute(
            f"UPDATE players SET {assignments} WHERE id=?",
            (*updates.values(), player_id),
        )
    return json_response({"id": player_id, "updated": list(updates)})


async def coach_tactics(request: web.Request) -> web.Response:
    await require_coach(request)
    if request.method == "GET":
        with database() as conn:
            row = conn.execute(
                "SELECT formation,is_live,annotations,updated_at FROM tactics WHERE id=1"
            ).fetchone()
            players = public_players(conn)
        try:
            annotations = json.loads(row["annotations"] or "[]")
        except (TypeError, ValueError):
            annotations = []
        return json_response({
            "formation": row["formation"],
            "is_live": bool(row["is_live"]),
            "annotations": annotations,
            "updated_at": row["updated_at"],
            "players": players,
        })

    check_origin(request)
    data = await read_json(request)
    formation = str(data.get("formation", "4-3-3"))
    if formation not in FORMATIONS:
        raise web.HTTPBadRequest(text="Formação não suportada.")
    is_live = bool(data.get("is_live", False))
    positions = data.get("positions", [])
    if not isinstance(positions, list) or len(positions) > 40:
        raise web.HTTPBadRequest(text="Lista de posições inválida.")

    allowed_tools = {"arrow", "line", "circle", "box", "zone", "draw", "text"}
    allowed_colors = {"#13c8f4", "#ff5364", "#38d79b", "#f4c84b", "#ffffff"}
    annotations = data.get("annotations", [])
    if not isinstance(annotations, list) or len(annotations) > 120:
        raise web.HTTPBadRequest(text="O quadro pode conter até 120 marcações.")
    clean_annotations = []
    for item in annotations:
        if not isinstance(item, dict) or item.get("tool") not in allowed_tools:
            raise web.HTTPBadRequest(text="Existe uma marcação tática inválida.")
        color = str(item.get("color", "#13c8f4")).lower()
        if color not in allowed_colors:
            raise web.HTTPBadRequest(text="Cor de marcação não permitida.")
        try:
            x1 = float(item["x1"])
            y1 = float(item["y1"])
            x2 = float(item["x2"])
            y2 = float(item["y2"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="Coordenadas de marcação inválidas.")
        if not all(0 <= value <= 100 for value in (x1, y1, x2, y2)):
            raise web.HTTPBadRequest(text="As marcações precisam ficar dentro do campo.")
        annotation = {
            "tool": item["tool"], "x1": x1, "y1": y1,
            "x2": x2, "y2": y2, "color": color,
        }
        if item["tool"] == "text":
            annotation["label"] = safe_text(item.get("label"), 36, "texto tático", True)
        clean_annotations.append(annotation)

    with database() as conn:
        valid_ids = {
            int(row["id"]) for row in conn.execute(
                "SELECT id FROM players WHERE status='active'"
            ).fetchall()
        }
        for item in positions:
            if not isinstance(item, dict):
                raise web.HTTPBadRequest(text="Posição inválida.")
            try:
                player_id = int(item["id"])
                x = float(item["x"])
                y = float(item["y"])
            except (KeyError, TypeError, ValueError):
                raise web.HTTPBadRequest(text="Coordenadas da tática inválidas.")
            if player_id not in valid_ids or not (3 <= x <= 97 and 3 <= y <= 97):
                raise web.HTTPBadRequest(text="Atleta ou coordenada fora do campo.")
            conn.execute(
                "UPDATE players SET x=?,y=? WHERE id=? AND status='active'",
                (x, y, player_id),
            )
        conn.execute(
            "UPDATE tactics SET formation=?,is_live=?,annotations=?,updated_at=? WHERE id=1",
            (formation, 1 if is_live else 0, json.dumps(clean_annotations), utc_now()),
        )
    return json_response({
        "saved": True, "formation": formation, "is_live": is_live,
        "annotations_count": len(clean_annotations),
    })



async def coach_competitions(request: web.Request) -> web.Response:
    await require_coach(request)
    with database() as conn:
        rows = conn.execute("SELECT * FROM competitions ORDER BY season DESC,name COLLATE NOCASE").fetchall()
        matches = conn.execute("SELECT * FROM matches WHERE status='completed'").fetchall()
    result = []
    for comp in rows:
        table = {}
        for match in matches:
            if (match["competition"] or "").casefold() != comp["name"].casefold():
                continue
            home = table.setdefault("Mystrix FC", {"club":"Mystrix FC","played":0,"wins":0,"draws":0,"losses":0,"gf":0,"ga":0,"points":0})
            away_name = match["opponent_name"]
            away = table.setdefault(away_name, {"club":away_name,"played":0,"wins":0,"draws":0,"losses":0,"gf":0,"ga":0,"points":0})
            sf, sa = int(match["score_for"] or 0), int(match["score_against"] or 0)
            for team, gf, ga in ((home,sf,sa),(away,sa,sf)):
                team["played"] += 1; team["gf"] += gf; team["ga"] += ga
                if gf > ga: team["wins"] += 1; team["points"] += 3
                elif gf == ga: team["draws"] += 1; team["points"] += 1
                else: team["losses"] += 1
        standings = sorted(table.values(), key=lambda x:(-x["points"],-(x["gf"]-x["ga"]),-x["gf"],x["club"].casefold()))
        result.append({**dict(comp),"standings":standings})
    return json_response(result)


async def create_competition(request: web.Request) -> web.Response:
    await require_coach(request); check_origin(request)
    data = await read_json(request)
    name = safe_text(data.get("name"), 80, "nome da competição", True)
    season = safe_text(data.get("season"), 24, "temporada")
    now = utc_now()
    with database() as conn:
        try:
            cur = conn.execute("INSERT INTO competitions(name,season,status,created_at) VALUES(?,?, 'active',?)",(name,season,now))
        except sqlite3.IntegrityError:
            raise web.HTTPConflict(text="Essa competição já está cadastrada nesta temporada.")
        item_id = int(cur.lastrowid)
    return json_response({"id":item_id,"name":name,"season":season}, status=201)


async def delete_competition(request: web.Request) -> web.Response:
    await require_coach(request); check_origin(request)
    item_id = int(request.match_info["competition_id"])
    with database() as conn:
        row = conn.execute("SELECT name FROM competitions WHERE id=?",(item_id,)).fetchone()
        if not row: raise web.HTTPNotFound(text="Competição não encontrada.")
        conn.execute("DELETE FROM competitions WHERE id=?",(item_id,))
    return json_response({"deleted":True})


async def coach_match_details(request: web.Request) -> web.Response:
    await require_coach(request)
    match_id = int(request.match_info["match_id"])
    with database() as conn:
        match = conn.execute("SELECT * FROM matches WHERE id=?",(match_id,)).fetchone()
        if not match: raise web.HTTPNotFound(text="Partida não encontrada.")
        events = conn.execute("""SELECT e.*,p.display_name FROM match_events e
            LEFT JOIN players p ON p.id=e.player_id WHERE e.match_id=? ORDER BY COALESCE(e.minute,999),e.id""",(match_id,)).fetchall()
        lineup = conn.execute("""SELECT l.*,p.display_name AS current_name FROM match_lineups l
            LEFT JOIN players p ON p.id=l.player_id WHERE l.match_id=? ORDER BY l.team,l.starter DESC,l.id""",(match_id,)).fetchall()
    return json_response({"match":serialize_match(match),"events":[dict(x) for x in events],"lineups":[dict(x) for x in lineup]})


async def save_match_details(request: web.Request) -> web.Response:
    await require_coach(request); check_origin(request)
    match_id = int(request.match_info["match_id"]); data = await read_json(request)
    events = data.get("events",[]); lineups = data.get("lineups",[])
    if not isinstance(events,list) or len(events)>100 or not isinstance(lineups,list) or len(lineups)>50:
        raise web.HTTPBadRequest(text="Eventos ou escalações excedem o limite permitido.")
    allowed_events={"goal","assist","yellow_card","red_card","substitution","note"}
    clean_events=[]
    clean_lineups=[]
    with database() as conn:
        if not conn.execute("SELECT id FROM matches WHERE id=?",(match_id,)).fetchone():
            raise web.HTTPNotFound(text="Partida não encontrada.")
        valid_ids={int(x["id"]) for x in conn.execute("SELECT id FROM players WHERE status='active'")}
        for item in events:
            if not isinstance(item,dict) or item.get("event_type") not in allowed_events:
                raise web.HTTPBadRequest(text="Tipo de evento inválido.")
            pid=item.get("player_id")
            if pid not in (None,""):
                try: pid=int(pid)
                except (TypeError,ValueError): raise web.HTTPBadRequest(text="Atleta inválido.")
                if pid not in valid_ids: raise web.HTTPBadRequest(text="Atleta não encontrado.")
            minute=item.get("minute")
            if minute not in (None,""):
                try: minute=int(minute)
                except (TypeError,ValueError): raise web.HTTPBadRequest(text="Minuto inválido.")
                if not 0<=minute<=150: raise web.HTTPBadRequest(text="Minuto fora do intervalo.")
            clean_events.append((match_id,pid,item["event_type"],minute,safe_text(item.get("description"),180,"descrição")))
        for item in lineups:
            if not isinstance(item,dict) or item.get("team") not in {"mystrix","opponent"}:
                raise web.HTTPBadRequest(text="Equipe da escalação inválida.")
            pid=item.get("player_id")
            if item["team"]=="mystrix":
                try: pid=int(pid)
                except (TypeError,ValueError): raise web.HTTPBadRequest(text="Selecione um atleta do Mystrix.")
                if pid not in valid_ids: raise web.HTTPBadRequest(text="Atleta não encontrado.")
                pname=""
            else:
                pid=None; pname=safe_text(item.get("player_name"),70,"nome do atleta adversário",True)
            clean_lineups.append((match_id,item["team"],pid,pname,safe_text(item.get("position"),30,"posição"),1 if item.get("starter",True) else 0))
        conn.execute("DELETE FROM match_events WHERE match_id=?",(match_id,))
        conn.execute("DELETE FROM match_lineups WHERE match_id=?",(match_id,))
        conn.executemany("INSERT INTO match_events(match_id,player_id,event_type,minute,description,created_at) VALUES(?,?,?,?,?,?)",[(m,p,t,n,d,utc_now()) for m,p,t,n,d in clean_events])
        conn.executemany("INSERT INTO match_lineups(match_id,team,player_id,player_name,position,starter) VALUES(?,?,?,?,?,?)",clean_lineups)
    return json_response({"saved":True,"events":len(clean_events),"lineups":len(clean_lineups)})


async def coach_player_history(request: web.Request) -> web.Response:
    await require_coach(request)
    player_id=int(request.match_info["player_id"])
    with database() as conn:
        player=conn.execute("SELECT id,display_name FROM players WHERE id=?",(player_id,)).fetchone()
        if not player: raise web.HTTPNotFound(text="Atleta não encontrado.")
        events=conn.execute("""SELECT e.*,m.opponent_name,m.match_date,m.competition,m.status,m.score_for,m.score_against
            FROM match_events e JOIN matches m ON m.id=e.match_id WHERE e.player_id=?
            ORDER BY COALESCE(m.match_date,'' ) DESC,e.id DESC""",(player_id,)).fetchall()
        lineup=conn.execute("""SELECT m.id,m.opponent_name,m.match_date,m.competition,m.status,m.score_for,m.score_against,l.position,l.starter
            FROM match_lineups l JOIN matches m ON m.id=l.match_id WHERE l.player_id=?
            ORDER BY COALESCE(m.match_date,'') DESC,m.id DESC""",(player_id,)).fetchall()
    return json_response({"player":dict(player),"events":[dict(x) for x in events],"matches":[dict(x) for x in lineup]})


async def public_player_career(request: web.Request) -> web.Response:
    """Public career log for an active Mystrix player; private coach notes are excluded."""
    try:
        player_id = int(request.match_info["player_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Atleta inválido.")
    with database() as conn:
        player = conn.execute(
            "SELECT id FROM players WHERE id=? AND status='active'",
            (player_id,),
        ).fetchone()
        if not player:
            raise web.HTTPNotFound(text="Atleta não encontrado.")

        appearances = conn.execute(
            """SELECT m.id AS match_id,m.opponent_name,m.match_date,m.competition,
                      m.score_for,m.score_against,l.position,l.starter
               FROM match_lineups l
               JOIN matches m ON m.id=l.match_id
               WHERE l.player_id=? AND l.team='mystrix' AND m.status='completed'
               ORDER BY COALESCE(NULLIF(m.match_date,''),m.updated_at) DESC,m.id DESC
               LIMIT 20""",
            (player_id,),
        ).fetchall()
        events = conn.execute(
            """SELECT e.id,e.event_type,e.minute,e.description,
                      m.id AS match_id,m.opponent_name,m.match_date,m.competition
               FROM match_events e
               JOIN matches m ON m.id=e.match_id
               WHERE e.player_id=? AND m.status='completed'
                 AND e.event_type IN ('goal','assist','yellow_card','red_card','substitution')
               ORDER BY COALESCE(NULLIF(m.match_date,''),m.updated_at) DESC,
                        COALESCE(e.minute,999),e.id DESC
               LIMIT 30""",
            (player_id,),
        ).fetchall()
        appearance_count = conn.execute(
            """SELECT COUNT(*) AS total
               FROM match_lineups l JOIN matches m ON m.id=l.match_id
               WHERE l.player_id=? AND l.team='mystrix' AND m.status='completed'""",
            (player_id,),
        ).fetchone()["total"]
    return json_response({
        "appearances": [dict(row) for row in appearances],
        "events": [dict(row) for row in events],
        "recorded_appearances": int(appearance_count),
    })


async def coach_strategies(request: web.Request) -> web.Response:
    await require_coach(request)
    if request.method=="GET":
        with database() as conn:
            rows=conn.execute("SELECT * FROM tactic_strategies ORDER BY updated_at DESC").fetchall()
        return json_response([{"id":x["id"],"name":x["name"],"formation":x["formation"],"positions":json.loads(x["positions_json"]),"annotations":json.loads(x["annotations_json"]),"updated_at":x["updated_at"]} for x in rows])
    check_origin(request); data=await read_json(request)
    name=safe_text(data.get("name"),70,"nome da estratégia",True)
    formation=data.get("formation","4-3-3")
    if formation not in FORMATIONS: raise web.HTTPBadRequest(text="Formação inválida.")
    positions=data.get("positions",[]); annotations=data.get("annotations",[])
    if not isinstance(positions,list) or len(positions)>40 or not isinstance(annotations,list) or len(annotations)>120:
        raise web.HTTPBadRequest(text="Estratégia inválida.")
    now=utc_now()
    with database() as conn:
        cur=conn.execute("INSERT INTO tactic_strategies(name,formation,positions_json,annotations_json,created_at,updated_at) VALUES(?,?,?,?,?,?)",(name,formation,json.dumps(positions),json.dumps(annotations),now,now))
    return json_response({"id":int(cur.lastrowid),"saved":True},status=201)


async def delete_strategy(request: web.Request) -> web.Response:
    await require_coach(request); check_origin(request)
    sid=int(request.match_info["strategy_id"])
    with database() as conn:
        cur=conn.execute("DELETE FROM tactic_strategies WHERE id=?",(sid,))
        if not cur.rowcount: raise web.HTTPNotFound(text="Estratégia não encontrada.")
    return json_response({"deleted":True})

async def player_skin(request: web.Request) -> web.Response:
    try:
        player_id = int(request.match_info["player_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Atleta inválido.")
    with database() as conn:
        row = conn.execute(
            "SELECT skin_data,skin_mime,status FROM players WHERE id=?",
            (player_id,),
        ).fetchone()
    if not row:
        raise web.HTTPNotFound()
    # Perfis fora do elenco continuam visíveis no gerenciador privado do técnico,
    # mas suas imagens não ficam públicas.
    if row["status"] != "active":
        await require_coach(request)
    cache_control = "public, max-age=120" if row["status"] == "active" else "private, no-store"
    return web.Response(
        body=bytes(row["skin_data"]), content_type=row["skin_mime"],
        headers={"Cache-Control": cache_control, "X-Content-Type-Options": "nosniff"},
    )


@web.middleware
async def security_headers(request: web.Request, handler) -> web.StreamResponse:
    response = await handler(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=()",
    )
    return response


def create_app() -> web.Application:
    initialize_database()
    app = web.Application(client_max_size=12 * 1024 * 1024, middlewares=[security_headers])
    app.router.add_get("/healthz", health)
    app.router.add_get("/", index_page)
    app.router.add_get("/coach", index_page)
    app.router.add_get("/api/state", public_state)
    app.router.add_get("/api/players/{player_id}/career", public_player_career)
    app.router.add_post("/api/applications", submit_application)
    app.router.add_post("/api/coach/login", coach_login)
    app.router.add_post("/api/coach/logout", coach_logout)
    app.router.add_get("/api/coach/me", coach_me)
    app.router.add_get("/api/coach/applications", coach_applications)
    app.router.add_get("/api/coach/applications/{application_id}/image/{kind}", application_image)
    app.router.add_post("/api/coach/applications/{application_id}/decision", decide_application)
    app.router.add_get("/api/coach/squad", coach_squad)
    app.router.add_get("/api/coach/matches", coach_matches)
    app.router.add_get("/api/coach/competitions", coach_competitions)
    app.router.add_post("/api/coach/competitions", create_competition)
    app.router.add_delete("/api/coach/competitions/{competition_id}", delete_competition)
    app.router.add_get("/api/coach/matches/{match_id}/details", coach_match_details)
    app.router.add_put("/api/coach/matches/{match_id}/details", save_match_details)
    app.router.add_get("/api/coach/players/{player_id}/history", coach_player_history)
    app.router.add_route("GET", "/api/coach/strategies", coach_strategies)
    app.router.add_post("/api/coach/strategies", coach_strategies)
    app.router.add_delete("/api/coach/strategies/{strategy_id}", delete_strategy)
    app.router.add_get("/api/coach/trophies", coach_trophies)
    app.router.add_post("/api/coach/trophies", create_trophy)
    app.router.add_patch("/api/coach/trophies/{trophy_id}", update_trophy)
    app.router.add_delete("/api/coach/trophies/{trophy_id}", delete_trophy)
    app.router.add_get("/media/trophy/{trophy_id}", trophy_image)
    app.router.add_get("/api/coach/legends", coach_legends)
    app.router.add_post("/api/coach/legends", create_legend)
    app.router.add_patch("/api/coach/legends/{legend_id}", update_legend)
    app.router.add_delete("/api/coach/legends/{legend_id}", delete_legend)
    app.router.add_get("/media/legend/{legend_id}", legend_image)
    app.router.add_post("/api/coach/matches", create_match)
    app.router.add_patch("/api/coach/matches/{match_id}", update_match)
    app.router.add_delete("/api/coach/matches/{match_id}", delete_match)
    app.router.add_get("/media/opponent/{match_id}", opponent_image)
    app.router.add_patch("/api/coach/players/{player_id}", update_player)
    app.router.add_route("GET", "/api/coach/tactics", coach_tactics)
    app.router.add_route("POST", "/api/coach/tactics", coach_tactics)
    app.router.add_get("/media/player/{player_id}", player_skin)
    app.router.add_static("/assets", ROOT / "assets", show_index=False)
    return app


if __name__ == "__main__":
    web.run_app(
        create_app(),
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080")),
        access_log=None,
    )
