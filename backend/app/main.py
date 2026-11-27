import os
import logging
logging.basicConfig(level=logging.INFO)
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, APIRouter, Depends, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from .limiter import limiter
from sqlalchemy import text
from sqlalchemy.orm import Session

from .database import engine, get_db
from . import models
from .auth import get_current_user_optional
from .routers import auth, months, charges, setup, export, stats, settings, categories, payment_methods, users, groups, budget, push, bank, search
from .scheduler import create_scheduler

models.Base.metadata.create_all(bind=engine)

# ── Migrations SQLite ──────────────────────────────────────────────────────────
with engine.connect() as _conn:
    # Colonnes charges
    for _col, _type in [
        ("installments_total", "INTEGER NOT NULL DEFAULT 1"),
        ("installments_left",  "INTEGER NOT NULL DEFAULT 1"),
        ("note",               "TEXT"),
    ]:
        try:
            _conn.execute(text(f"ALTER TABLE charges ADD COLUMN {_col} {_type}"))
            _conn.commit()
        except Exception:
            pass

    # Colonne category sur budget_entries
    try:
        _conn.execute(text("ALTER TABLE budget_entries ADD COLUMN category TEXT"))
        _conn.commit()
    except Exception:
        pass

    # Détail du libellé bancaire, carte et date d'achat ; cartes de chaque utilisateur
    for ddl in ("ALTER TABLE bank_transactions ADD COLUMN detail VARCHAR",
                "ALTER TABLE bank_transactions ADD COLUMN card_last4 VARCHAR",
                "ALTER TABLE bank_transactions ADD COLUMN purchase_date VARCHAR",
                "ALTER TABLE bank_transactions ADD COLUMN note VARCHAR",
                "ALTER TABLE users ADD COLUMN card_digits VARCHAR",
                "ALTER TABLE users ADD COLUMN notif_partner BOOLEAN NOT NULL DEFAULT 1",
                "ALTER TABLE users ADD COLUMN notif_bank BOOLEAN NOT NULL DEFAULT 1",
                "ALTER TABLE users ADD COLUMN notif_reminder BOOLEAN NOT NULL DEFAULT 1",
                "ALTER TABLE users ADD COLUMN notif_budget BOOLEAN NOT NULL DEFAULT 1",
                "ALTER TABLE users ADD COLUMN session_key VARCHAR",
                "ALTER TABLE bank_connections ADD COLUMN oauth_state VARCHAR"):
        try:
            _conn.execute(text(ddl))
            _conn.commit()
        except Exception:
            pass

    # Clé de session des comptes existants : préfixe « legacy- » pour que les jetons d'avant la v1.1.1
    # (sans clé) restent valables jusqu'à leur expiration, sans déconnecter personne à la mise à jour
    _conn.execute(text("UPDATE users SET session_key = 'legacy-' || lower(hex(randomblob(16))) WHERE session_key IS NULL"))
    # Codes d'invitation de 8 caractères (32 bits, se devinaient) : remplacés par des codes de 96 bits
    import secrets as _secrets
    for (_gid,) in _conn.execute(text("SELECT id FROM groups WHERE length(invite_code) < 24")).fetchall():
        _conn.execute(text("UPDATE groups SET invite_code=:c WHERE id=:g"), {"c": _secrets.token_hex(12).upper(), "g": _gid})
    _conn.commit()

    # Colonne installment_amount sur charges (paiement en plusieurs fois au centime près)
    try:
        _conn.execute(text("ALTER TABLE charges ADD COLUMN installment_amount REAL"))
        _conn.commit()
    except Exception:
        pass

    # Colonne actual_amount sur charges
    try:
        _conn.execute(text("ALTER TABLE charges ADD COLUMN actual_amount REAL"))
        _conn.commit()
    except Exception:
        pass

    # Colonne validated_by sur months
    try:
        _conn.execute(text("ALTER TABLE months ADD COLUMN validated_by INTEGER REFERENCES users(id)"))
        _conn.commit()
    except Exception:
        pass

    # Colonne currency sur groups
    try:
        _conn.execute(text("ALTER TABLE groups ADD COLUMN currency TEXT NOT NULL DEFAULT 'EUR'"))
        _conn.commit()
    except Exception:
        pass

    # Colonne display_name sur users
    try:
        _conn.execute(text("ALTER TABLE users ADD COLUMN display_name TEXT"))
        _conn.commit()
    except Exception:
        pass

    # Génération VAPID keys si absentes
    _pub = _conn.execute(text("SELECT value FROM app_config WHERE key='vapid_public'")).fetchone()
    if not _pub:
        try:
            from py_vapid import Vapid
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, PrivateFormat, NoEncryption
            import base64
            _v = Vapid()
            _v.generate_keys()
            _pub_bytes = _v.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
            _pub_key   = base64.urlsafe_b64encode(_pub_bytes).decode('utf-8').rstrip('=')
            _priv_key  = _v.private_key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()).decode('utf-8')
            _conn.execute(text("INSERT INTO app_config (key, value) VALUES ('vapid_public', :v)"),  {"v": _pub_key})
            _conn.execute(text("INSERT INTO app_config (key, value) VALUES ('vapid_private', :v)"), {"v": _priv_key})
            _conn.commit()
        except Exception as _e:
            import logging; logging.getLogger(__name__).warning("VAPID key generation failed: %s", _e)

    # Migration : nouvelles colonnes group_id
    for _table in ["months", "categories", "payment_methods"]:
        try:
            _conn.execute(text(f"ALTER TABLE {_table} ADD COLUMN group_id INTEGER REFERENCES groups(id)"))
            _conn.commit()
        except Exception:
            pass

    # Migration : catégories lowercase → capitalisées
    _cat_remap = {
        "maison": "Maison", "voiture": "Voiture", "alimentation": "Alimentation",
        "divertissement": "Divertissement", "projet": "Projet", "voyage": "Voyage",
        "sante": "Santé", "epargne": "Épargne", "autre": "Autre",
    }
    for _old, _new in _cat_remap.items():
        try:
            _conn.execute(text("UPDATE charges SET category=:new WHERE category=:old"), {"new": _new, "old": _old})
            _conn.commit()
        except Exception:
            pass

    # Migration : supprimer le UNIQUE sur categories.name et payment_methods.name
    # (SQLite ne permet pas DROP CONSTRAINT, il faut recréer les tables)
    # Détection fiable : cherche dans le sql de la table ET dans les index séparés
    def _has_unique_on_name(table):
        tbl_sql = _conn.execute(text(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=:t"
        ), {"t": table}).fetchone()
        has_inline = tbl_sql and "UNIQUE" in (tbl_sql[0] or "").upper()
        has_idx = _conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=:t AND name LIKE '%name%'"
        ), {"t": table}).fetchone()
        return bool(has_inline or has_idx)

    if _has_unique_on_name("categories"):
        _conn.execute(text("DROP TABLE IF EXISTS categories_new"))
        _conn.execute(text("""
            CREATE TABLE categories_new (
                id INTEGER PRIMARY KEY,
                group_id INTEGER REFERENCES groups(id),
                name VARCHAR NOT NULL,
                icon VARCHAR NOT NULL,
                color VARCHAR NOT NULL,
                sort_order INTEGER DEFAULT 0
            )
        """))
        _conn.execute(text("INSERT INTO categories_new SELECT id, group_id, name, icon, color, sort_order FROM categories"))
        _conn.execute(text("DROP TABLE categories"))
        _conn.execute(text("ALTER TABLE categories_new RENAME TO categories"))
        _conn.commit()

    if _has_unique_on_name("payment_methods"):
        _conn.execute(text("DROP TABLE IF EXISTS payment_methods_new"))
        _conn.execute(text("""
            CREATE TABLE payment_methods_new (
                id INTEGER PRIMARY KEY,
                group_id INTEGER REFERENCES groups(id),
                name VARCHAR NOT NULL,
                sort_order INTEGER DEFAULT 0
            )
        """))
        _conn.execute(text("INSERT INTO payment_methods_new SELECT id, group_id, name, sort_order FROM payment_methods"))
        _conn.execute(text("DROP TABLE payment_methods"))
        _conn.execute(text("ALTER TABLE payment_methods_new RENAME TO payment_methods"))
        _conn.commit()

    # Migration : remplacer le UNIQUE(year, month) par UNIQUE(group_id, year, month) sur months
    _months_sql = _conn.execute(text(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='months'"
    )).fetchone()
    _old_months_constraint = _months_sql and "group_id" not in (_months_sql[0] or "").lower() and "unique" in (_months_sql[0] or "").lower()
    # On cherche uniquement les index qui n'ont pas group_id ET dont le nom suggère un ancien UNIQUE sans group_id
    _months_idx = _conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='months' AND name NOT LIKE 'sqlite_autoindex_%' AND name NOT LIKE 'ix_%' AND sql NOT LIKE '%group_id%'"
    )).fetchone()
    if _old_months_constraint or _months_idx:
        _conn.execute(text("DROP TABLE IF EXISTS months_new"))
        _conn.execute(text("""
            CREATE TABLE months_new (
                id INTEGER PRIMARY KEY,
                group_id INTEGER REFERENCES groups(id),
                label VARCHAR NOT NULL,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                user1_share INTEGER DEFAULT 50,
                user1_transferred BOOLEAN DEFAULT 0,
                user2_transferred BOOLEAN DEFAULT 0,
                validated_by INTEGER REFERENCES users(id),
                UNIQUE (group_id, year, month)
            )
        """))
        _conn.execute(text("""
            INSERT INTO months_new
            SELECT id, group_id, label, year, month, user1_share,
                   user1_transferred, user2_transferred,
                   CASE WHEN typeof(validated_by) != 'null' THEN validated_by ELSE NULL END
            FROM months
        """))
        _conn.execute(text("DROP TABLE months"))
        _conn.execute(text("ALTER TABLE months_new RENAME TO months"))
        _conn.commit()

    # Migration : table bank_transactions
    try:
        _conn.execute(text("""
            CREATE TABLE IF NOT EXISTS bank_transactions (
                id INTEGER PRIMARY KEY,
                month_id INTEGER NOT NULL REFERENCES months(id),
                saltedge_id VARCHAR NOT NULL UNIQUE,
                date VARCHAR NOT NULL,
                description VARCHAR NOT NULL,
                amount REAL NOT NULL,
                category VARCHAR,
                account_name VARCHAR,
                is_card BOOLEAN NOT NULL DEFAULT 0
            )
        """))
        _conn.commit()
    except Exception:
        pass

    # Migration : colonne is_card sur bank_transactions
    try:
        _conn.execute(text("ALTER TABLE bank_transactions ADD COLUMN is_card BOOLEAN NOT NULL DEFAULT 0"))
        _conn.commit()
    except Exception:
        pass

    # Migration : tables bank_connections et bank_accounts
    try:
        _conn.execute(text("""
            CREATE TABLE IF NOT EXISTS bank_connections (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                saltedge_customer_id VARCHAR NOT NULL,
                saltedge_connection_id VARCHAR,
                provider_name VARCHAR,
                provider_code VARCHAR,
                status VARCHAR DEFAULT 'pending'
            )
        """))
        _conn.commit()
    except Exception:
        pass
    try:
        _conn.execute(text("""
            CREATE TABLE IF NOT EXISTS bank_accounts (
                id INTEGER PRIMARY KEY,
                connection_id INTEGER NOT NULL REFERENCES bank_connections(id),
                saltedge_account_id VARCHAR NOT NULL,
                name VARCHAR NOT NULL,
                nature VARCHAR,
                currency VARCHAR DEFAULT 'EUR',
                enabled BOOLEAN DEFAULT 1
            )
        """))
        _conn.commit()
    except Exception:
        pass

    # Migration : auto-créer un groupe pour les installations d'avant les groupes (données sans groupe).
    # Seulement s'il existe de telles données : sur une installation neuve, deux inscrits sans couple
    # ne doivent pas être mis ensemble au redémarrage.
    _users = _conn.execute(text("SELECT id FROM users ORDER BY id")).fetchall()
    _groups = _conn.execute(text("SELECT id FROM groups")).fetchall()
    _legacy = _conn.execute(text("SELECT 1 FROM months WHERE group_id IS NULL LIMIT 1")).fetchone()
    if 1 <= len(_users) <= 2 and len(_groups) == 0 and _legacy:
        _share_cfg = _conn.execute(text("SELECT value FROM app_config WHERE key='default_user1_share'")).fetchone()
        _share = int(_share_cfg[0]) if _share_cfg else 50
        _code = _secrets.token_hex(12).upper()
        _u1 = _users[0][0]
        _u2 = _users[1][0] if len(_users) >= 2 else None
        _app_lang = os.environ.get("APP_LANG", "en").lower()
        _default_group_names = {"en": "My budget", "fr": "Notre budget"}
        _default_group_name = _default_group_names.get(_app_lang, "My budget")
        _conn.execute(text(
            "INSERT INTO groups (name, invite_code, default_share, user1_id, user2_id, currency) VALUES (:n, :c, :s, :u1, :u2, 'EUR')"
        ), {"n": _default_group_name, "c": _code, "s": _share, "u1": _u1, "u2": _u2})
        _conn.commit()
        _gid = _conn.execute(text("SELECT id FROM groups WHERE invite_code=:c"), {"c": _code}).fetchone()[0]
        # Rattacher les données existantes au groupe
        _conn.execute(text("UPDATE months SET group_id=:g WHERE group_id IS NULL"), {"g": _gid})
        _conn.execute(text("UPDATE categories SET group_id=:g WHERE group_id IS NULL"), {"g": _gid})
        _conn.execute(text("UPDATE payment_methods SET group_id=:g WHERE group_id IS NULL"), {"g": _gid})
        _conn.commit()

# Moyens de paiement : les anciennes dépenses récurrentes gardaient « carte » ou « prelevement »
# alors que la liste du groupe dit « Carte » et « Prélèvement » ; on les aligne sur la liste
# (sans tenir compte des majuscules ni des accents). Sans effet une fois fait.
def _fold(s):
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn").casefold().strip()

with engine.connect() as _conn:
    _fixed = 0
    for (_gid,) in _conn.execute(text("SELECT id FROM groups")).fetchall():
        _names = {_fold(n): n for (n,) in _conn.execute(text("SELECT name FROM payment_methods WHERE group_id=:g"), {"g": _gid})}
        for _cid, _pt in _conn.execute(text(
            "SELECT c.id, c.payment_type FROM charges c JOIN months m ON m.id = c.month_id "
            "WHERE m.group_id=:g AND c.payment_type IS NOT NULL"), {"g": _gid}).fetchall():
            _good = _names.get(_fold(_pt))
            if _good and _good != _pt:
                _conn.execute(text("UPDATE charges SET payment_type=:p WHERE id=:i"), {"p": _good, "i": _cid})
                _fixed += 1
    # Transactions bancaires dont le mois n'existe plus (ancienne suppression groupée de mois)
    _conn.execute(text("DELETE FROM bank_transactions WHERE month_id NOT IN (SELECT id FROM months)"))
    _conn.commit()

@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler = create_scheduler()
    scheduler.start()
    yield
    scheduler.shutdown()

# Documentation de l'API (/docs) seulement avec DEBUG=1 : inutile en usage normal, et elle détaille l'API
_DEBUG = os.environ.get("DEBUG", "") == "1"
app = FastAPI(title="CoWallet", lifespan=lifespan,
              docs_url="/docs" if _DEBUG else None, redoc_url="/redoc" if _DEBUG else None,
              openapi_url="/openapi.json" if _DEBUG else None)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
# Pas de CORS : l'interface est servie par ce même serveur, aucun autre site n'a à appeler l'API

# ── API routes (all under /api) ───────────────────────────────────────────────
api_router = APIRouter(prefix="/api")
api_router.include_router(setup.router)
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(groups.router)
api_router.include_router(months.router)
api_router.include_router(charges.router)
api_router.include_router(export.router)
api_router.include_router(stats.router)
api_router.include_router(settings.router)
api_router.include_router(categories.router)
api_router.include_router(payment_methods.router)
api_router.include_router(budget.router)
api_router.include_router(push.router)
api_router.include_router(bank.router)
api_router.include_router(search.router)

app.include_router(api_router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/config")
def get_config(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user_optional)):
    """Configuration exposée au frontend : groupe si authentifié, sinon infos minimales."""
    if current_user:
        group = db.query(models.Group).filter(
            (models.Group.user1_id == current_user.id) |
            (models.Group.user2_id == current_user.id)
        ).first()
        if group:
            return {
                "setup_needed":        False,
                "has_group":           True,
                "group_id":            group.id,
                "group_name":          group.name if group.name not in {"My budget", "Notre budget"} else None,
                "currency":            group.currency,
                "invite_code":         group.invite_code if group.user2_id is None else None,
                "user1_username":      group.user1.get_display_name(),
                "user1_login":        group.user1.username,
                "user2_username":      group.user2.get_display_name() if group.user2 else None,
                "user2_login":        group.user2.username if group.user2 else None,
                "default_user1_share": group.default_share,
                "my_cards":            current_user.card_digits or "",
                "notif": {k: bool(getattr(current_user, f"notif_{k}")) for k in ("partner", "bank", "reminder", "budget")},
            }
    return {
        "setup_needed": False,
        "has_group":    False,
    }


# ── Frontend static files (single-image mode) ─────────────────────────────────
_FRONTEND_DIST = Path(__file__).parent.parent / "frontend_dist"

if (_FRONTEND_DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(_FRONTEND_DIST / "assets")), name="static_assets")


@app.get("/{full_path:path}")
async def spa_handler(full_path: str):
    # Une adresse d'API inconnue répond 404, pas la page de l'application
    if full_path == "api" or full_path.startswith("api/"):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    if _FRONTEND_DIST.exists():
        try:
            candidate = (_FRONTEND_DIST / full_path).resolve()
        except (ValueError, OSError):   # caractère nul ou chemin illisible : page de l'application
            return FileResponse(str(_FRONTEND_DIST / "index.html"))
        # Jamais de fichier hors du dossier du front (chemins avec « .. »)
        if full_path and candidate.is_relative_to(_FRONTEND_DIST.resolve()) and candidate.is_file():
            headers = {}
            if full_path in ("sw.js",) or full_path.endswith(".webmanifest"):
                headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return FileResponse(str(candidate), headers=headers)
        return FileResponse(str(_FRONTEND_DIST / "index.html"))
    return {"detail": "Frontend not available"}
