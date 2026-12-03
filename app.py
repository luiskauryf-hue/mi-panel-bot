# SEBASTIÁN MEGA v11 — Backend único
# Un solo dueño del bot de Telegram (webhook), cola por perfil, estado deseado persistente.
# La extensión NO contiene el token: se autentica con una api_key por perfil.
# fix21: alarma repetida hasta confirmar (cuenta_bloqueada / aviso_amarillo) +
# parada de emergencia de TODOS los perfiles al detectar un baneo.
import os, json, time, hmac, hashlib, secrets, threading, html, shutil, random
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import requests
from flask import Flask, request, jsonify, session, redirect, url_for, render_template, render_template_string, abort, send_file
from jinja2 import TemplateNotFound
from flask_cors import CORS
from sqlalchemy import create_engine, Column, Integer, String, Boolean, Float, DateTime, Text, ForeignKey, UniqueConstraint
from sqlalchemy.orm import declarative_base, sessionmaker, relationship

RD_TZ = ZoneInfo("America/Santo_Domingo")
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///panel_v11.db")
# Render Postgres suele entregar postgres:// -> SQLAlchemy 2 necesita postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "")
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "")
INTERNAL_SECRET = os.environ.get("INTERNAL_SECRET", TELEGRAM_WEBHOOK_SECRET)
OUTBOUND_ENABLED = os.environ.get("OUTBOUND_ENABLED", "1") == "1"
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")  # opcional: URL pública del servicio (para el botón de la mini app)

def public_base_url():
    if PUBLIC_URL: return PUBLIC_URL
    try:
        if request and request.host_url: return request.host_url.rstrip("/")
    except Exception: pass
    return "https://mi-panel-bot.onrender.com"
TG_TIMEOUT = 10
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", os.path.join(os.path.dirname(__file__), "uploads"))
os.makedirs(UPLOAD_DIR, exist_ok=True)

engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()

def now_utc():
    return datetime.now(timezone.utc)
def rd_now():
    return now_utc().astimezone(RD_TZ)
def rd_hhmm():
    return rd_now().strftime("%H:%M")
def rd_date():
    return rd_now().strftime("%Y-%m-%d")
def hash_key(key: str) -> str:
    return hashlib.sha256((key or "").encode()).hexdigest()
def esc(s):
    return html.escape(str(s or ""), quote=False)

class Profile(Base):
    __tablename__ = "profiles"
    id = Column(Integer, primary_key=True)
    dolphin_id = Column(String, unique=True, nullable=False, index=True)
    codigo = Column(String, nullable=False)
    modelo = Column(String, default=""); telefono = Column(String, default="")
    ubicacion = Column(String, default=""); texto = Column(Text, default="")
    foto_url = Column(String, default=""); enlace_anuncio = Column(String, default="")
    last_photo_path = Column(String, default="")  # copia local de la última foto resuelta (tarjeta Mini App)
    client_token = Column(String, default="")  # llave secreta del enlace directo de la cliente (sin Telegram)
    last_error_type = Column(String, default="")  # último error reportado por la extensión (alarma)
    last_error_at = Column(DateTime(timezone=True), nullable=True)
    last_error_alert_at = Column(DateTime(timezone=True), nullable=True)  # cuándo salió el último aviso (dedupe 30 min)
    # fix21: alarma repetida hasta confirmar (solo cuenta_bloqueada y aviso_amarillo).
    alarm_unacked_type = Column(String, default="")  # tipo de alarma abierta sin confirmar ("" = ninguna)
    alarm_unacked_at = Column(DateTime(timezone=True), nullable=True)  # cuándo se levantó la alarma
    alarm_last_repeat_at = Column(DateTime(timezone=True), nullable=True)  # cuándo salió la última repetición
    silence_alerted = Column(Boolean, default=False)  # aviso de silencio ya enviado (se limpia al bumpear)
    paused = Column(Boolean, default=False); schedule_paused = Column(Boolean, default=False)
    # fix18: pausa/reanudar en lote ESCALONADA. pending_paused = estado al que debe pasar
    # el perfil cuando llegue pending_paused_at (lo aplica tick, de uno en uno).
    pending_paused = Column(Boolean, nullable=True)
    pending_paused_at = Column(DateTime(timezone=True), nullable=True)
    interval_min = Column(Integer, default=16)
    pause_at_rd = Column(String, default=""); resume_at_rd = Column(String, default="")
    next_bump_at_utc = Column(DateTime(timezone=True), nullable=True)
    last_bump_at_utc = Column(DateTime(timezone=True), nullable=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    bumps_today = Column(Integer, default=0); bumps_date = Column(String, default="")
    bumps_total = Column(Integer, default=0)
    is_rental = Column(Boolean, default=False)
    client_chat_id = Column(String, default=""); client_name = Column(String, default="")
    rental_expires_at = Column(DateTime(timezone=True), nullable=True)
    rental_expired = Column(Boolean, default=False)
    last_text_edit_at = Column(Float, default=0); last_location_edit_at = Column(Float, default=0)
    api_key_hash = Column(String, default="")
    created_at = Column(DateTime(timezone=True), default=now_utc)

class Group(Base):
    __tablename__ = "groups"
    id = Column(Integer, primary_key=True); nombre = Column(String, unique=True, nullable=False)

class ProfileGroup(Base):
    __tablename__ = "profile_groups"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, ForeignKey("profiles.id"), nullable=False)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=False)
    __table_args__ = (UniqueConstraint("profile_id", "group_id"),)

class Command(Base):
    __tablename__ = "commands"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, ForeignKey("profiles.id"), nullable=False, index=True)
    type = Column(String, nullable=False)  # pause|resume|bump_now|photo|set_config
    payload = Column(Text, default="{}")
    idempotency_key = Column(String, unique=True, nullable=False)
    status = Column(String, default="pending")  # pending|acked|failed
    attempts = Column(Integer, default=0)
    # fix18: entrega escalonada — el heartbeat no entrega la orden antes de esta hora.
    deliver_after = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=now_utc)
    acked_at = Column(DateTime(timezone=True), nullable=True); ack_detail = Column(Text, default="")

class TelegramUpdate(Base):
    __tablename__ = "telegram_updates"
    update_id = Column(Integer, primary_key=True); received_at = Column(DateTime(timezone=True), default=now_utc)

class OutboundMessage(Base):
    __tablename__ = "outbound_messages"
    id = Column(Integer, primary_key=True)
    chat_id = Column(String, nullable=False); kind = Column(String, default="message")
    text = Column(Text, default=""); photo_path = Column(String, default="")
    reply_markup = Column(Text, default="")
    status = Column(String, default="pending"); attempts = Column(Integer, default=0)
    not_before = Column(Float, default=0); created_at = Column(DateTime(timezone=True), default=now_utc)

class PendingInput(Base):
    __tablename__ = "pending_inputs"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, nullable=False); chat_id = Column(String, nullable=False)
    user_id = Column(String, default=""); field = Column(String, nullable=False)
    expires_at = Column(Float, nullable=False)
    payload = Column(Text, default="")

class RentalOffer(Base):
    __tablename__ = "rental_offers"
    id = Column(Integer, primary_key=True)
    days = Column(Integer, nullable=False, default=7)
    price = Column(Float, nullable=False, default=0)
    label = Column(String, default="")
    is_offer = Column(Boolean, default=False)
    active = Column(Boolean, default=True)
    sort = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), default=now_utc)

Base.metadata.create_all(engine)
# Migracion segura para bases ya creadas (Postgres/SQLite): agrega payload si falta.
try:
    from sqlalchemy import text as _sql_text
    with engine.begin() as _conn:
        _conn.execute(_sql_text("ALTER TABLE pending_inputs ADD COLUMN payload TEXT DEFAULT ''"))
except Exception:
    pass
try:
    from sqlalchemy import text as _sql_text2
    with engine.begin() as _conn2:
        _conn2.execute(_sql_text2("ALTER TABLE profiles ADD COLUMN last_photo_path TEXT DEFAULT ''"))
except Exception:
    pass
try:
    from sqlalchemy import text as _sql_text3
    with engine.begin() as _conn3:
        _conn3.execute(_sql_text3("ALTER TABLE profiles ADD COLUMN client_token TEXT DEFAULT ''"))
except Exception:
    pass
# fix16 (alarma de errores + silencio): columnas nuevas en profiles, una por una.
for _col_sql in (
    "ALTER TABLE profiles ADD COLUMN last_error_type TEXT DEFAULT ''",
    "ALTER TABLE profiles ADD COLUMN last_error_at TIMESTAMP",
    "ALTER TABLE profiles ADD COLUMN last_error_alert_at TIMESTAMP",
    "ALTER TABLE profiles ADD COLUMN silence_alerted BOOLEAN DEFAULT FALSE",
    "ALTER TABLE profiles ADD COLUMN silence_alerted BOOLEAN DEFAULT 0",
):
    try:
        from sqlalchemy import text as _sql_text4
        with engine.begin() as _conn4:
            _conn4.execute(_sql_text4(_col_sql))
    except Exception:
        pass
# fix18 (escalón en lote): pausa programada por perfil + entrega diferida de órdenes.
# OJO Postgres: BOOLEAN sin DEFAULT 0 (nullable, sin default: vale NULL hasta programarse).
for _col_sql18 in (
    "ALTER TABLE profiles ADD COLUMN pending_paused BOOLEAN",
    "ALTER TABLE profiles ADD COLUMN pending_paused_at TIMESTAMP",
    "ALTER TABLE commands ADD COLUMN deliver_after TIMESTAMP",
):
    try:
        from sqlalchemy import text as _sql_text18
        with engine.begin() as _conn18:
            _conn18.execute(_sql_text18(_col_sql18))
    except Exception:
        pass
# fix21 (alarma repetida hasta confirmar): columnas nuevas en profiles, una por una.
# Postgres-safe: TEXT con DEFAULT '' y TIMESTAMP sin default (nullable).
for _col_sql21 in (
    "ALTER TABLE profiles ADD COLUMN alarm_unacked_type TEXT DEFAULT ''",
    "ALTER TABLE profiles ADD COLUMN alarm_unacked_at TIMESTAMP",
    "ALTER TABLE profiles ADD COLUMN alarm_last_repeat_at TIMESTAMP",
):
    try:
        from sqlalchemy import text as _sql_text21
        with engine.begin() as _conn21:
            _conn21.execute(_sql_text21(_col_sql21))
    except Exception:
        pass

app = Flask(__name__)

LOGIN_HTML = '<!doctype html><html lang="es" data-theme="dark"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Panel v11 — Acceso</title>\n<script>try{var t=localStorage.getItem(\'sm_theme\');if(t===\'light\'||t===\'dark\'){document.documentElement.dataset.theme=t;}}catch(e){}</script>\n<style>\n:root{color-scheme:dark;--bg:#0f172a;--card:#1e293b;--border:#334155;--input-bg:#0f172a;--input-border:#475569;--text:#e2e8f0;--muted:#94a3b8;--accent:#059669;--accent-hover:#047857;--err:#fda4af;--focus:#38bdf8;--shadow:0 10px 30px rgba(0,0,0,.45)}\nhtml[data-theme="light"]{color-scheme:light;--bg:#eef2f7;--card:#ffffff;--border:#dbe3ee;--input-bg:#ffffff;--input-border:#c3cede;--text:#0f172a;--muted:#5b6b82;--accent:#059669;--accent-hover:#047857;--err:#be123c;--focus:#0284c7;--shadow:0 10px 30px rgba(15,23,42,.12)}\n*{box-sizing:border-box}\nbody{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);display:grid;place-items:center;min-height:100vh;margin:0;padding:16px}\n.card{background:var(--card);border:1px solid var(--border);box-shadow:var(--shadow);padding:28px 24px;border-radius:16px;width:min(92vw,380px)}\nh1{font-size:22px;margin:0 0 14px}\nlabel{display:block;font-size:14px;color:var(--muted)}\ninput,button{width:100%;padding:12px;border-radius:10px;border:1px solid var(--input-border);margin-top:8px;font-size:16px;font-family:inherit}\ninput{background:var(--input-bg);color:var(--text)}\nbutton{background:var(--accent);color:#fff;border:0;font-weight:700;cursor:pointer;min-height:46px}\nbutton:hover{background:var(--accent-hover)}\ninput:focus-visible,button:focus-visible{outline:2px solid var(--focus);outline-offset:2px}\n.err{color:var(--err)}\n.theme-btn{width:auto;margin-top:14px;padding:8px 14px;min-height:40px;background:transparent;color:var(--text);border:1px solid var(--border);font-weight:600;font-size:14px}\n.theme-btn:hover{background:var(--bg)}\n</style></head>\n<body><form class="card" method="post"><h1>Panel SEBASTIÁN MEGA v11</h1>{% if error %}<p class="err">{{error}}</p>{% endif %}<label>Contraseña del panel<input type="password" name="password" required autofocus></label><button>Entrar</button><button type="button" id="themeToggle" class="theme-btn" aria-label="Cambiar entre modo oscuro y claro">☀️ Claro</button></form><script>(function(){var b=document.getElementById(\'themeToggle\');if(!b)return;function paint(){b.textContent=document.documentElement.dataset.theme===\'light\'?\'🌙 Oscuro\':\'☀️ Claro\';}b.addEventListener(\'click\',function(){var n=document.documentElement.dataset.theme===\'light\'?\'dark\':\'light\';document.documentElement.dataset.theme=n;try{localStorage.setItem(\'sm_theme\',n);}catch(e){}paint();});paint();})();</script></body></html>\n'
INDEX_HTML = '<!doctype html><html lang="es" data-theme="dark"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Panel v11</title>\n<script>try{var t=localStorage.getItem(\'sm_theme\');if(t===\'light\'||t===\'dark\'){document.documentElement.dataset.theme=t;}}catch(e){}</script>\n<style>\n:root{color-scheme:dark;--bg:#020617;--card:#0f172a;--subcard:#1e293b;--border:#1e293b;--input-bg:#1e293b;--input-border:#334155;--text:#e2e8f0;--muted:#94a3b8;--accent:#059669;--accent-hover:#047857;--danger:#be123c;--danger-hover:#9f1239;--warn-bg:#451a03;--warn-border:#f59e0b;--warn-text:#fde68a;--code-bg:#1e293b;--focus:#38bdf8;--shadow:0 1px 3px rgba(0,0,0,.45)}\nhtml[data-theme="light"]{color-scheme:light;--bg:#eef2f7;--card:#ffffff;--subcard:#f1f5f9;--border:#dbe3ee;--input-bg:#ffffff;--input-border:#c3cede;--text:#0f172a;--muted:#5b6b82;--accent:#059669;--accent-hover:#047857;--danger:#be123c;--danger-hover:#9f1239;--warn-bg:#fffbeb;--warn-border:#f59e0b;--warn-text:#92400e;--code-bg:#eef2f7;--focus:#0284c7;--shadow:0 1px 3px rgba(15,23,42,.10)}\n*{box-sizing:border-box}\nbody{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);margin:0;line-height:1.45}\n.wrap{max-width:1100px;margin:auto;padding:16px}\n.topbar{display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:12px;margin:4px 0 8px}\n.topbar h1{margin:0}\n.top-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}\n.top-actions form{margin:0}\n.sub{color:var(--muted);margin:4px 0 0}\n.card{background:var(--card);border:1px solid var(--border);box-shadow:var(--shadow);border-radius:14px;padding:18px;margin:14px 0}\n.subcard{background:var(--subcard)}\nh1{font-size:26px}\nh2{font-size:19px;margin:2px 0 12px}\nh3{font-size:17px;margin:2px 0 8px}\nh3 small{color:var(--muted);font-weight:500}\np{margin:8px 0}\nsmall{color:var(--muted)}\ninput,select,textarea{padding:10px;border-radius:10px;border:1px solid var(--input-border);background:var(--input-bg);color:var(--text);font-size:16px;font-family:inherit}\nbutton{background:var(--accent);color:#fff;border:0;font-weight:700;cursor:pointer;padding:10px 16px;border-radius:10px;font-size:15px;min-height:42px;font-family:inherit}\nbutton:hover{background:var(--accent-hover)}\nbutton.danger{background:var(--danger)}\nbutton.danger:hover{background:var(--danger-hover)}\n.theme-btn{background:var(--card);color:var(--text);border:1px solid var(--border);font-weight:600}\n.theme-btn:hover{background:var(--subcard)}\ninput:focus-visible,select:focus-visible,textarea:focus-visible,button:focus-visible,summary:focus-visible{outline:2px solid var(--focus);outline-offset:2px}\n.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr));gap:10px}\n.grid input,.grid select,.grid textarea{width:100%;margin-top:4px}\n.grid label{display:block;font-size:14px;color:var(--muted)}\n.grid input[type="checkbox"]{width:auto;margin:0 6px 0 0;vertical-align:middle}\n.warn{background:var(--warn-bg);color:var(--warn-text);border:1px solid var(--warn-border);padding:14px;border-radius:12px;word-break:break-all;margin:12px 0}\ncode{background:var(--code-bg);padding:2px 6px;border-radius:6px;font-size:14px}\ndetails{margin-top:12px}\nsummary{cursor:pointer;font-weight:600;padding:8px 0}\ndetails form{margin-top:8px}\n.card form{margin-bottom:4px}\n@media (max-width:560px){.wrap{padding:10px}.card{padding:14px}h1{font-size:22px}button{min-height:46px}.topbar{flex-direction:column}}\n</style></head>\n<body><div class="wrap"><header class="topbar"><div><h1>Panel SEBASTIÁN MEGA v11</h1><p class="sub">Hora RD: {{rd}} · Backend único · Cola por perfil</p></div><div class="top-actions"><button type="button" id="themeToggle" class="theme-btn" aria-label="Cambiar entre modo oscuro y claro">☀️ Claro</button><form method="post" action="/logout"><button>Salir</button></form></div></header>\n{% if new_key %}<div class="warn"><b>Clave API nueva para {{new_codigo}} (cópiala ahora, no se vuelve a mostrar):</b><br><code>{{new_key}}</code><br>Pégala en el popup de la extensión v11 de ese perfil Dolphin.</div>{% endif %}\n<div class="card"><h2>+ Registrar perfil</h2><form method="post" action="/profiles"><input type="hidden" name="csrf" value="{{csrf}}"><div class="grid">\n<input name="dolphin_id" placeholder="ID Dolphin" required><input name="codigo" placeholder="Código (ej. Perfil-3)" required>\n<input name="modelo" placeholder="Modelo"><input name="telefono" placeholder="Teléfono"><input name="ubicacion" placeholder="Ubicación">\n<input name="foto_url" placeholder="URL foto"><input name="enlace_anuncio" placeholder="Enlace anuncio">\n<input name="interval_min" type="number" value="16" min="1"><label>Pausa RD <input name="pause_at_rd" type="time"></label><label>Reanuda RD <input name="resume_at_rd" type="time"></label>\n<select name="is_rental"><option value="0">Propio</option><option value="1">Renta</option></select>\n<input name="client_name" placeholder="Cliente (renta)"><input name="client_chat_id" placeholder="Chat ID cliente"><label>Vence renta <input name="rental_expires_at" type="datetime-local"></label>\n<textarea name="texto" placeholder="Texto del anuncio"></textarea></div><button>Guardar y generar clave</button></form></div>\n<div class="card"><h2>⏰ Horario para varios perfiles (RD)</h2><form method="post" action="/schedules/apply"><input type="hidden" name="csrf" value="{{csrf}}"><div class="grid"><label><input type="checkbox" name="all_profiles" value="1"> 🌐 Todos los perfiles</label>{% for p in profiles %}<label><input type="checkbox" name="profile_ids" value="{{p.id}}"> {{p.codigo}}</label>{% endfor %}<label>Apagado RD <input name="pause_at_rd" type="time"></label><label>Encendido RD <input name="resume_at_rd" type="time"></label><label><input type="checkbox" name="clear_schedule" value="1"> ❌ Quitar horario a los marcados</label></div><button>Aplicar horario a marcados</button></form></div><div class="card"><h2>Grupos</h2><form method="post" action="/groups"><input type="hidden" name="csrf" value="{{csrf}}"><input name="nombre" placeholder="Nombre del grupo" required><button>Crear grupo</button></form>\n<p>{% for g in groups %}<code>{{g.nombre}}</code> {% endfor %}</p></div>\n<div class="card"><h2>💰 Ofertas de alquiler</h2><p>Estas son las opciones que la cliente ve al tocar <b>PAGAR SERVICIO</b> en su pantalla. Puedes agregar, <b>editar días y precio</b>, activar/desactivar o borrar cuando quieras; el cambio se ve al instante en su pantalla. El cobro lo coordinas tú: al elegir una, te llega el aviso a Telegram y tú extiendes el vencimiento desde aquí (Editar perfil).</p><form method="post" action="/offers"><input type="hidden" name="csrf" value="{{csrf}}"><div class="grid"><label>Días <input name="days" type="number" min="1" value="7" required></label><label>Precio $ <input name="price" type="number" min="0" step="0.01" placeholder="100" required></label><label>Etiqueta (opcional) <input name="label" placeholder="Ej. Popular"></label><label>Orden <input name="sort" type="number" value="0"></label><label><input type="checkbox" name="is_offer" value="1"> 🏷️ Es oferta (sello OFERTA)</label><label><input type="checkbox" name="active" value="1" checked> ✅ Activa (visible)</label></div><button>Agregar oferta</button></form>{% for o in offers %}<div class="card subcard"><form method="post" action="/offers/{{o.id}}/edit"><input type="hidden" name="csrf" value="{{csrf}}"><div class="grid"><label>Días <input name="days" type="number" min="1" value="{{o.days}}" required></label><label>Precio $ <input name="price" type="number" min="0" step="0.01" value="{{o.price}}" required></label><label>Etiqueta <input name="label" value="{{o.label or \'\'}}"></label><label>Orden <input name="sort" type="number" value="{{o.sort}}"></label><label><input type="checkbox" name="is_offer" value="1" {% if o.is_offer %}checked{% endif %}> 🏷️ Es oferta</label><label><input type="checkbox" name="active" value="1" {% if o.active %}checked{% endif %}> ✅ Activa</label></div><button>Guardar cambios</button></form><form method="post" action="/offers/{{o.id}}/toggle" style="display:inline"><input type="hidden" name="csrf" value="{{csrf}}"><button>{{\'Desactivar\' if o.active else \'Activar\'}}</button></form> <form method="post" action="/offers/{{o.id}}/delete" style="display:inline" onsubmit="return confirm(\'¿Borrar esta oferta?\')"><input type="hidden" name="csrf" value="{{csrf}}"><button class="danger">Borrar</button></form></div>{% else %}<p>Sin ofertas todavía. Agrega la primera arriba (ej. 7 días por $100).</p>{% endfor %}</div>\n{% for p in profiles %}<div class="card"><h3>{{p.codigo}} <small>({{p.modelo or \'Sin nombre\'}})</small> — {{\'🔴 PAUSADA\' if p.paused else \'🟢 ACTIVA\'}}{% if p.is_rental %} · RENTA{% if p.rental_expired %} VENCIDA{% endif %}{% endif %}</h3>\n<p>Dolphin: <code>{{p.dolphin_id}}</code> · Tel: {{p.telefono or \'N/A\'}} · Ubicación: {{p.ubicacion or \'N/A\'}}<br>\nIntervalo: {{p.interval_min}} min · Pausa RD: {{p.pause_at_rd or \'—\'}} · Reanuda RD: {{p.resume_at_rd or \'—\'}}<br>\nÚltimo bump: {{p.last_bump_at_utc or \'Sin actividad\'}} · Bumps hoy: {{p.bumps_today}} · Total: {{p.bumps_total}} · Última señal: {{p.last_seen_at or \'nunca\'}}{% if errors.get(p.id) %}<br>🚨 <b>Último error:</b> {{errors.get(p.id)}}{% endif %}</p>\n<form method="post" action="/profiles/{{p.id}}/toggle" style="display:inline"><input type="hidden" name="csrf" value="{{csrf}}"><button>{{\'Reanudar\' if p.paused else \'Pausar\'}}</button></form>\n<form method="post" action="/profiles/{{p.id}}/photo" style="display:inline"><input type="hidden" name="csrf" value="{{csrf}}"><button>📸 Foto</button></form><form method="post" action="/profiles/{{p.id}}/regen-key" style="display:inline"><input type="hidden" name="csrf" value="{{csrf}}"><button>Regenerar clave API</button></form>{% if p.is_rental %}<div style="margin-top:8px">🔗 <b>Enlace de la cliente:</b> {% if p.client_token %}<input readonly value="{{base_url}}/cliente/{{p.client_token}}" onclick="this.select()" style="width:min(560px,90%)"> <form method="post" action="/profiles/{{p.id}}/client-link" style="display:inline"><input type="hidden" name="csrf" value="{{csrf}}"><input type="hidden" name="regen" value="1"><button>Generar enlace nuevo</button></form><br><small>Cópialo y envíaselo a la cliente (ej. por WhatsApp). Al generar uno nuevo, el enlace viejo deja de servir.</small>{% else %}<form method="post" action="/profiles/{{p.id}}/client-link" style="display:inline"><input type="hidden" name="csrf" value="{{csrf}}"><button>Generar enlace</button></form>{% endif %}</div>{% endif %}\n<form method="post" action="/profiles/{{p.id}}/delete" style="display:inline" onsubmit="return confirm(\'¿Eliminar este perfil?\')"><input type="hidden" name="csrf" value="{{csrf}}"><button class="danger">Borrar</button></form>\n<details><summary>Editar</summary><form method="post" action="/profiles/{{p.id}}/edit"><input type="hidden" name="csrf" value="{{csrf}}"><div class="grid">\n<input name="modelo" value="{{p.modelo or \'\'}}" placeholder="Modelo"><input name="telefono" value="{{p.telefono or \'\'}}" placeholder="Teléfono">\n<input name="ubicacion" value="{{p.ubicacion or \'\'}}" placeholder="Ubicación"><input name="interval_min" type="number" value="{{p.interval_min}}">\n<label>Pausa RD <input name="pause_at_rd" type="time" value="{{p.pause_at_rd or \'\'}}"></label><label>Reanuda RD <input name="resume_at_rd" type="time" value="{{p.resume_at_rd or \'\'}}"></label>\n<select name="is_rental"><option value="0" {% if not p.is_rental %}selected{% endif %}>Propio</option><option value="1" {% if p.is_rental %}selected{% endif %}>Renta</option></select>\n<input name="client_name" value="{{p.client_name or \'\'}}" placeholder="Cliente"><input name="client_chat_id" value="{{p.client_chat_id or \'\'}}" placeholder="Chat ID cliente">\n<label>Vence <input name="rental_expires_at" type="datetime-local"></label><input name="foto_url" value="{{p.foto_url or \'\'}}" placeholder="URL foto de la modelo"><input name="enlace_anuncio" value="{{p.enlace_anuncio or \'\'}}" placeholder="Enlace del anuncio"><textarea name="texto">{{p.texto or \'\'}}</textarea></div><button>Guardar cambios</button></form></details></div>\n{% else %}<p>Sin perfiles todavía.</p>{% endfor %}\n</div><script>(function(){var b=document.getElementById(\'themeToggle\');if(!b)return;function paint(){b.textContent=document.documentElement.dataset.theme===\'light\'?\'🌙 Oscuro\':\'☀️ Claro\';}b.addEventListener(\'click\',function(){var n=document.documentElement.dataset.theme===\'light\'?\'dark\':\'light\';document.documentElement.dataset.theme=n;try{localStorage.setItem(\'sm_theme\',n);}catch(e){}paint();});paint();})();</script></body></html>\n'

def render_page(name, **ctx):
    # Siempre usar las pantallas v11 de adentro del archivo.
    # La carpeta templates del repo puede tener la pantalla vieja (form /agregar).
    return render_template_string(LOGIN_HTML if name=='login.html' else INDEX_HTML, **ctx)

app.secret_key = os.environ.get("SECRET_KEY", secrets.token_hex(32))
CORS(app, resources={r"/api/*": {"origins": "*"}})

def db():
    return SessionLocal()

# ---------- Telegram saliente: una sola cola con rate-limit ----------
def enqueue_telegram(sess, chat_id, text="", reply_markup=None, photo_path="", caption=""):
    if not chat_id:
        return
    kind = "photo" if photo_path else "message"
    body = caption if kind == "photo" else text
    sess.add(OutboundMessage(chat_id=str(chat_id), kind=kind, text=body, photo_path=photo_path or "",
                             reply_markup=json.dumps(reply_markup) if reply_markup else ""))
    sess.commit()

def edit_telegram_message(chat_id, message_id, text, reply_markup=None):
    # fix17: edita un mensaje ya enviado (toggles ✅/⬜ de "varios": UN solo panel,
    # sin mandar un mensaje nuevo por cada toque). Directo por API, igual que
    # answerCallbackQuery: la cola saliente es solo para mensajes nuevos.
    # Devuelve True si Telegram aceptó la edición; si falla (mensaje viejo, borrado,
    # sin cambios, etc.), el llamador manda un mensaje nuevo por la cola.
    if not TELEGRAM_BOT_TOKEN or not message_id:
        return False
    payload = {"chat_id": str(chat_id), "message_id": int(message_id), "text": text[:4096], "parse_mode": "HTML"}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/editMessageText", json=payload, timeout=TG_TIMEOUT)
        return bool(r.ok and (r.json() or {}).get("ok"))
    except Exception:
        return False

def _tg_send_once(msg):
    if not TELEGRAM_BOT_TOKEN:
        return False, 0, "sin token"
    try:
        if msg.kind == "photo" and msg.photo_path and os.path.exists(msg.photo_path):
            with open(msg.photo_path, "rb") as f:
                data = {"chat_id": msg.chat_id, "caption": msg.text[:1024], "parse_mode": "HTML"}
                if msg.reply_markup: data["reply_markup"] = msg.reply_markup
                r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto", data=data, files={"photo": f}, timeout=TG_TIMEOUT)
        else:
            payload = {"chat_id": msg.chat_id, "text": msg.text[:4096], "parse_mode": "HTML"}
            if msg.reply_markup: payload["reply_markup"] = json.loads(msg.reply_markup)
            r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", json=payload, timeout=TG_TIMEOUT)
        if msg.kind == "photo" and not r.ok and r.status_code != 429:
            # Respaldo: si la foto falla, manda el texto para que no se pierda el reporte.
            try:
                payload = {"chat_id": msg.chat_id, "text": msg.text[:4096], "parse_mode": "HTML"}
                if msg.reply_markup: payload["reply_markup"] = json.loads(msg.reply_markup)
                r2 = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", json=payload, timeout=TG_TIMEOUT)
                if r2.ok: return True, 0, "foto falló, texto enviado"
            except Exception: pass
        if r.status_code == 429:
            retry = 5
            try: retry = int(r.json().get("parameters", {}).get("retry_after", 5))
            except Exception: pass
            return False, retry, "429"
        return r.ok, 0, r.text[:200]
    except Exception as e:
        return False, 5, str(e)[:200]

def outbound_worker():
    while True:
        try:
            sess = db()
            msg = sess.query(OutboundMessage).filter_by(status="pending").filter(OutboundMessage.not_before <= time.time()).order_by(OutboundMessage.id).first()
            if not msg:
                sess.close(); time.sleep(0.5); continue
            ok, retry_after, detail = _tg_send_once(msg)
            msg.attempts += 1
            if ok:
                msg.status = "sent"
                if msg.photo_path and os.path.exists(msg.photo_path):
                    try: os.remove(msg.photo_path)
                    except Exception: pass
            elif retry_after:
                msg.not_before = time.time() + retry_after
                if msg.attempts >= 8: msg.status = "failed"
            else:
                msg.not_before = time.time() + 5
                if msg.attempts >= 5: msg.status = "failed"
            sess.commit(); sess.close()
            time.sleep(1.1)  # escalonado global 1-2 s entre envíos
        except Exception:
            time.sleep(2)

if OUTBOUND_ENABLED and os.environ.get("FLASK_ENV") != "testing":
    threading.Thread(target=outbound_worker, daemon=True).start()

# ---------- Estado deseado / comandos ----------
def make_command(sess, profile, ctype, payload, idem_prefix, deliver_after=None):
    key = f"{idem_prefix}:{profile.id}:{ctype}"
    existing = sess.query(Command).filter_by(idempotency_key=key).first()
    if existing: return existing
    cmd = Command(profile_id=profile.id, type=ctype, payload=json.dumps(payload or {}), idempotency_key=key, deliver_after=deliver_after)
    sess.add(cmd); return cmd

def apply_desired(sess, profile, paused=None, interval_min=None, pause_at_rd=None, resume_at_rd=None):
    if paused is not None:
        _was_paused = bool(profile.paused)
        profile.paused = bool(paused)
        # Una orden inmediata (un perfil, panel, cajita) gana sobre cualquier pausa
        # escalonada pendiente: se cancela lo programado.
        profile.pending_paused = None; profile.pending_paused_at = None
        if not paused and _was_paused:
            # fix19: al reanudar, el próximo bump queda en +1 min. Es la referencia
            # limpia de la alerta de silencio (usa next_bump_at vencido como gracia):
            # sin esto, un next_bump_at viejo en el pasado dispararía un aviso falso
            # justo al reanudar.
            profile.next_bump_at_utc = now_utc() + timedelta(minutes=1)
        elif not paused and not profile.next_bump_at_utc:
            profile.next_bump_at_utc = now_utc() + timedelta(minutes=int(profile.interval_min or 16))
    if interval_min is not None: profile.interval_min = max(1, int(interval_min))
    if pause_at_rd is not None: profile.pause_at_rd = pause_at_rd or ""
    if resume_at_rd is not None: profile.resume_at_rd = resume_at_rd or ""

def fan_out(sess, profiles, ctype, payload, idem_prefix, paused=None):
    # fix18 — ESCALÓN: en lote, nada cambia todo a la vez.
    # - pause/resume a varios: NO se voltea `paused` al instante. Se programa el cambio
    #   por perfil (pending_paused + hora) con 8-15 s al azar entre uno y otro, y tick()
    #   lo aplica de uno en uno creando la orden en ese momento. Si llega otra orden
    #   contraria antes, reemplaza a la pendiente.
    # - foto/bump_now a varios: la orden se crea con deliver_after escalonado; el
    #   heartbeat no la entrega hasta que llegue su turno.
    # - Un solo perfil: inmediato, como siempre.
    cmds = []
    stagger = len(profiles) > 1
    acc = 0  # segundos acumulados: el primero sale ya, cada siguiente espera su turno
    base = now_utc()
    for i, p in enumerate(profiles):
        if i > 0: acc += random.randint(8, 15)
        turn_at = base + timedelta(seconds=acc)
        if paused is not None and stagger:
            p.pending_paused = bool(paused); p.pending_paused_at = turn_at
            continue  # la orden pause/resume la crea tick() al aplicar el cambio
        pl = dict(payload or {}); pl.setdefault("delay_seconds", 0)
        if paused is not None: apply_desired(sess, p, paused=paused)
        cmds.append(make_command(sess, p, ctype, pl, idem_prefix, deliver_after=(turn_at if stagger else None)))
    sess.commit(); return cmds

def schedule_should_pause(profile, t=None):
    t = t or rd_hhmm(); pa = profile.pause_at_rd or ""; ra = profile.resume_at_rd or ""
    if pa and ra:
        return (pa <= t < ra) if pa < ra else (t >= pa or t < ra)
    if pa: return t >= pa
    if ra: return t < ra
    return False

# ---------- fix21: alarma repetida hasta confirmar + parada de emergencia ----------
# Dos alarmas DISTINTAS, solo para el chat admin (nunca al cliente de renta):
#  - cuenta_bloqueada (baneo): alarma que se repite cada ~60 s hasta que Luis
#    toque «✅ Recibido», Y parada de emergencia de TODOS los perfiles (de uno
#    en uno, con el escalón de fan_out) una sola vez por evento de baneo.
#  - aviso_amarillo: la misma alarma repetida, SIN parar nada (Luis entra y lo
#    resuelve a mano: OK -> botón azul).
# Los demás tipos de error y el aviso de silencio quedan EXACTAMENTE como
# estaban (un solo aviso, dedupe 30 min): esta lógica no los toca.
ALARM_REPEAT_TYPES = {"cuenta_bloqueada", "aviso_amarillo"}
ALARM_SEVERITY = {"aviso_amarillo": 1, "cuenta_bloqueada": 2}  # el baneo manda sobre el amarillo
ALARM_REPEAT_SEC = 60  # cada cuánto se repite la alarma sin confirmar
ALARM_LABELS = {
    "cuenta_bloqueada": "Cuenta bloqueada por el sitio",
    "aviso_amarillo": "Aviso amarillo sin corregir",
}

def _alarm_kb(p, etype):
    return {"inline_keyboard": [[{"text": "✅ Recibido", "callback_data": f"adm:ack_alarm:{p.id}:{etype}"}]]}

def _alarm_text(p, etype, repeat=False, stopped=0):
    hora = rd_now().strftime("%I:%M %p")
    if etype == "cuenta_bloqueada":
        txt = f"🚨 <b>ALARMA DE BANEO</b>\n<b>{esc(p.codigo)}</b> — {ALARM_LABELS[etype]} ({hora} RD)"
        if stopped:
            txt += f"\n🛑 Parada de emergencia: pausando TODOS los perfiles ({stopped}) de uno en uno."
    else:
        txt = f"🚨 <b>{esc(p.codigo)}</b> — {ALARM_LABELS.get(etype, etype)} ({hora} RD)\nEntra a ese perfil y resuélvelo (OK → botón azul)."
    if repeat:
        txt += "\n🔁 Sigue sin confirmar. Toca «✅ Recibido» para detener la repetición."
    else:
        txt += "\nToca «✅ Recibido» para confirmar."
    return txt

def _clear_alarm(p):
    p.alarm_unacked_type = ""; p.alarm_unacked_at = None; p.alarm_last_repeat_at = None

def _emergency_stop_all(sess, source_profile):
    # Parada de emergencia por baneo: TODOS los perfiles, de uno en uno
    # (fan_out + pending_paused, el escalón de fix18). Nada se reanuda solo:
    # se apaga la marca de horario para que el fin de la ventana RD no
    # reanude perfiles tras la emergencia; Luis reanuda a mano cuando decida.
    profiles = sess.query(Profile).order_by(Profile.id).all()
    for pr in profiles:
        pr.schedule_paused = False
    fan_out(sess, profiles, "pause", {"reason": "emergency_ban"},
            f"emergency-ban:{source_profile.id}:{int(now_utc().timestamp())}", paused=True)
    return len(profiles)

def tick(sess):
    changed = []
    for p in sess.query(Profile).all():
        # Vencimiento de renta
        exp = p.rental_expires_at
        if exp is not None and exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if p.is_rental and exp is not None and not p.rental_expired and now_utc() >= exp:
            p.rental_expired = True; p.paused = True
            p.pending_paused = None; p.pending_paused_at = None  # el vencimiento gana sobre lo programado
            make_command(sess, p, "pause", {"reason": "rental_expired"}, f"expire:{p.id}:{int(p.rental_expires_at.timestamp())}")
            if p.client_chat_id: enqueue_telegram(sess, p.client_chat_id, "🔒 Tu renta venció y el anuncio quedó pausado. Escribe a soporte para renovar.")
            if ADMIN_CHAT_ID: enqueue_telegram(sess, ADMIN_CHAT_ID, f"🔒 Renta vencida: <b>{esc(p.codigo)}</b> pausado automáticamente.")
            changed.append(p.codigo); continue
        # fix18: pausa/reanudar ESCALONADA programada por fan_out. Al llegar su turno,
        # se voltea el estado y se crea la orden en ese momento (de uno en uno).
        if getattr(p, "pending_paused", None) is not None and p.pending_paused_at is not None:
            _pat = p.pending_paused_at if p.pending_paused_at.tzinfo else p.pending_paused_at.replace(tzinfo=timezone.utc)
            if now_utc() >= _pat:
                _target = bool(p.pending_paused)
                p.pending_paused = None; p.pending_paused_at = None
                if _target != bool(p.paused):
                    p.paused = _target
                    if not _target:
                        # fix19: referencia limpia al reanudar (ver apply_desired).
                        p.next_bump_at_utc = now_utc() + timedelta(minutes=1)
                    make_command(sess, p, "pause" if _target else "resume", {"reason": "stagger"}, f"stagger:{p.id}:{int(_pat.timestamp())}")
                    changed.append(p.codigo)
        # Horario RD por ventana (no minuto exacto)
        should = schedule_should_pause(p)
        if should and not p.paused:
            p.paused = True; p.schedule_paused = True
            p.pending_paused = None; p.pending_paused_at = None  # el horario manda sobre lo programado
            make_command(sess, p, "pause", {"reason": "schedule_rd"}, f"sched-pause:{p.id}:{rd_date()}:{p.pause_at_rd}")
            changed.append(p.codigo)
        elif not should and p.schedule_paused:
            p.paused = False; p.schedule_paused = False
            p.pending_paused = None; p.pending_paused_at = None
            p.next_bump_at_utc = now_utc() + timedelta(minutes=1)
            make_command(sess, p, "resume", {"reason": "schedule_rd"}, f"sched-resume:{p.id}:{rd_date()}:{p.resume_at_rd}")
            changed.append(p.codigo)
        # Aviso de silencio: perfil activo (no pausado, fuera de su ventana de apagado
        # RD, renta no vencida) que lleva demasiado sin reportar bump. Cubre el hueco
        # que la alarma de la extensión no ve: botón BUMP TO TOP visible pero el sitio
        # rechazando en bucle, o la pestaña muerta (el heartbeat del fondo sigue vivo
        # aunque la pestaña no ejecute nada). Dos condiciones:
        #  - sin bump por más de max(45 min, intervalo×2 + 15 min), y
        #  - el próximo bump vencido por más de (intervalo + 5 min).
        # La segunda condición es la gracia tras reanudar: al reanudar (manual, escalón
        # u horario) next_bump_at queda en +1 min, así que no salta un aviso falso
        # mientras el primer bump está en camino; si en ~intervalo+5 min no salió,
        # algo está pegado de verdad. Un solo aviso hasta que vuelva a bumpear.
        if (not p.paused) and (not p.rental_expired) and (not schedule_should_pause(p)) and (not getattr(p, "silence_alerted", False)) and getattr(p, "pending_paused", None) is None:
            _ref = p.last_bump_at_utc or p.created_at
            _nbt = p.next_bump_at_utc
            if _ref is not None and _nbt is not None:
                if _ref.tzinfo is None: _ref = _ref.replace(tzinfo=timezone.utc)
                if _nbt.tzinfo is None: _nbt = _nbt.replace(tzinfo=timezone.utc)
                _iv = int(p.interval_min or 16)
                _sin_bump_min = int((now_utc() - _ref).total_seconds() // 60)
                _vencido_min = int((now_utc() - _nbt).total_seconds() // 60)
                if _sin_bump_min > max(45, _iv * 2 + 15) and _vencido_min > _iv + 5:
                    p.silence_alerted = True
                    _txt = f"{_sin_bump_min//60}h {_sin_bump_min%60}m" if _sin_bump_min >= 60 else f"{_sin_bump_min}m"
                    if ADMIN_CHAT_ID: enqueue_telegram(sess, ADMIN_CHAT_ID, f"🔇 <b>{esc(p.codigo)}</b> lleva {_txt} sin bumpear")
                    changed.append(p.codigo)
        # fix21: repetidor de la alarma sin confirmar (baneo / aviso amarillo).
        # Cada ~60 s vuelve a avisar SOLO al chat admin hasta que Luis toque
        # «✅ Recibido» o el perfil se recupere (un bump nuevo limpia la alarma
        # en report-bump). No pausa ni reanuda nada por sí mismo.
        _at = getattr(p, "alarm_unacked_type", "") or ""
        if _at in ALARM_REPEAT_TYPES and ADMIN_CHAT_ID:
            _last = getattr(p, "alarm_last_repeat_at", None) or getattr(p, "alarm_unacked_at", None)
            if _last is not None:
                if _last.tzinfo is None: _last = _last.replace(tzinfo=timezone.utc)
                if (now_utc() - _last).total_seconds() >= ALARM_REPEAT_SEC:
                    p.alarm_last_repeat_at = now_utc()
                    enqueue_telegram(sess, ADMIN_CHAT_ID, _alarm_text(p, _at, repeat=True), _alarm_kb(p, _at))
                    changed.append(p.codigo)
        # Bump vencido y perfil vivo (<5 min). Si tiene una pausa escalonada en camino,
        # no crearle un bump que quedaría huérfano al apagarse.
        if (not p.paused) and getattr(p, "pending_paused", None) is not True and p.next_bump_at_utc and p.last_seen_at:
            nbt = p.next_bump_at_utc if p.next_bump_at_utc.tzinfo else p.next_bump_at_utc.replace(tzinfo=timezone.utc)
            lst = p.last_seen_at if p.last_seen_at.tzinfo else p.last_seen_at.replace(tzinfo=timezone.utc)
            if now_utc() >= nbt and (now_utc() - lst).total_seconds() < 300:
                pending = sess.query(Command).filter_by(profile_id=p.id, type="bump_now", status="pending").first()
                if not pending:
                    make_command(sess, p, "bump_now", {"reason": "due"}, f"bump-due:{p.id}:{int(nbt.timestamp())}")
    sess.commit(); return changed

def tick_worker():
    while True:
        try:
            sess = db(); tick(sess); sess.close()
        except Exception: pass
        time.sleep(15)  # fix18: 15 s (antes 60) para que el escalón de 8-15 s se aplique fino
if os.environ.get("FLASK_ENV") != "testing":
    threading.Thread(target=tick_worker, daemon=True).start()

# ---------- Teclados ----------
def kb_admin_profile(p):
    return {"inline_keyboard": [
        [{"text": "⏸️ Pausar", "callback_data": f"adm:pause:{p.id}"}, {"text": "▶️ Reanudar", "callback_data": f"adm:resume:{p.id}"}],
        [{"text": "⏸️ Pausar todas", "callback_data": "adm:pause_all"}, {"text": "▶️ Reanudar todas", "callback_data": "adm:resume_all"}],
        [{"text": "⏰ Programar pausa", "callback_data": f"adm:menu_pause:{p.id}"}, {"text": "⏰ Programar reanudar", "callback_data": f"adm:menu_resume:{p.id}"}],
        [{"text": "🕒 Último bump", "callback_data": f"adm:last_bump:{p.id}"}, {"text": "⚡ Bump ahora", "callback_data": f"adm:bump:{p.id}"}],
        [{"text": "⏱️ Minutos", "callback_data": f"adm:menu_interval:{p.id}"}, {"text": "📊 Ver todos", "callback_data": "adm:status"}],
        [{"text": "📸 Foto", "callback_data": f"adm:photo:{p.id}"}],
    ]}
def kb_global():
    return {"keyboard": [[{"text": "📊 Ver Estados (🟢/🔴)"}, {"text": "📸 Foto de Todos"}], [{"text": "⏸️ Pausar todas"}, {"text": "▶️ Reanudar todas"}], [{"text": "⏰ Horarios"}, {"text": "👥 Varios"}], [{"text": "📋 Resumen de hoy"}]], "resize_keyboard": True, "is_persistent": True}
def fmt_ampm(hhmm):
    if not hhmm or ":" not in hhmm: return "No"
    h, m = map(int, hhmm.split(":")); ap = "PM" if h >= 12 else "AM"; h = h % 12 or 12
    return f"{h:02d}:{m:02d} {ap}"
def profile_status_line(p):
    alive = bool(p.last_seen_at and (now_utc() - (p.last_seen_at if p.last_seen_at.tzinfo else p.last_seen_at.replace(tzinfo=timezone.utc))).total_seconds() < 300)
    icon = "🟢" if (not p.paused and alive) else ("🔴" if p.paused else "⚪")
    nxt = ""
    if p.next_bump_at_utc and not p.paused:
        nbt = p.next_bump_at_utc if p.next_bump_at_utc.tzinfo else p.next_bump_at_utc.replace(tzinfo=timezone.utc)
        secs = max(0, int((nbt - now_utc()).total_seconds())); nxt = f"Próx: {secs//60}m {secs%60}s"
    return f"{icon} <b>{esc(p.codigo)}</b> — {'PAUSADA' if p.paused else 'Activa'} {nxt} | Pausa {fmt_ampm(p.pause_at_rd)} Reanuda {fmt_ampm(p.resume_at_rd)} | {'en línea' if alive else 'sin señal'}" + (f" | ⏳ {'apagándose…' if p.pending_paused else 'encendiéndose…'}" if getattr(p, "pending_paused", None) is not None else "")

def send_rental_menu(sess, chat_id, p):
    if p.rental_expired:
        kb = {"inline_keyboard": [[{"text": "📋 Abrir mi anuncio", "web_app": {"url": public_base_url() + "/renta/app"}}], [{"text": "💚 Pagar servicio / Renovar", "callback_data": f"sop_pagar_{p.id}"}], [{"text": "🆘 Ayuda / Soporte", "callback_data": f"renta_help_{p.id}"}]]}
        enqueue_telegram(sess, chat_id, "🔒 Tu renta venció. Toca <b>Pagar servicio</b> para renovar o escribe a soporte.", kb); return
    now = time.time(); left = 86400 - (now - float(p.last_text_edit_at or 0))
    btn_edit = "✏️ Editar Texto (Disponible)" if left <= 0 else f"🔒 Editar Texto ({int(left//3600)}h {int((left%3600)//60)}m)"
    vence = p.rental_expires_at.astimezone(RD_TZ).strftime("%A %d/%m/%Y %I:%M %p") if p.rental_expires_at else "Consultar con soporte"
    faltan = ""
    if p.rental_expires_at:
        _exp = p.rental_expires_at if p.rental_expires_at.tzinfo else p.rental_expires_at.replace(tzinfo=timezone.utc)
        seg = int((_exp - now_utc()).total_seconds())
        if seg > 0: faltan = f" (Faltan {seg//86400}d {seg%86400//3600}h)"
    prox = p.next_bump_at_utc.astimezone(RD_TZ).strftime("%I:%M %p") if p.next_bump_at_utc else "—"
    txt = (f"📋 <b>CONTROL DE TU ANUNCIO ({esc(p.codigo)})</b>\n\n• <b>Estado:</b> {'🟢 ACTIVO' if not p.paused else '🔴 PAUSADO'}\n"
           f"• <b>Ubicación:</b> {esc(p.ubicacion or 'Sin definir')}\n• <b>⏳ Vence renta:</b> {esc(vence)}{faltan}\n"
           f"• <b>🔥 Próximo bump:</b> {prox} (RD) · <b>Bumps hoy:</b> {p.bumps_today}\n• <b>Fotos / Borrado:</b> 🔒 Bloqueados por seguridad\n\nToca un botón:")
    kb = {"inline_keyboard": [
        [{"text": "📋 Abrir mi anuncio", "web_app": {"url": public_base_url() + "/renta/app"}}],
        [{"text": "⏸️ Pausar Anuncio" if not p.paused else "▶️ Encender Anuncio", "callback_data": f"renta_toggle_{p.id}"}],
        [{"text": "📸 Ver foto de mi anuncio", "callback_data": f"renta_foto_{p.id}"}],
        [{"text": "📍 Cambiar Dirección", "callback_data": f"renta_dir_{p.id}"}],
        [{"text": btn_edit, "callback_data": f"renta_edit_{p.id}"}],
        [{"text": "💚 Pagar servicio / Renovar", "callback_data": f"sop_pagar_{p.id}"}],
        [{"text": "🆘 Ayuda / Soporte", "callback_data": f"renta_help_{p.id}"}]]}
    enqueue_telegram(sess, chat_id, txt, kb)

def set_pending(sess, p, chat_id, user_id, field):
    sess.query(PendingInput).filter_by(profile_id=p.id, chat_id=str(chat_id)).delete()
    sess.add(PendingInput(profile_id=p.id, chat_id=str(chat_id), user_id=str(user_id or ""), field=field, expires_at=time.time()+600)); sess.commit()

# ---------- Horarios flexibles: uno / varios marcados / todos ----------
def _pend_payload(pend):
    try: return json.loads(pend.payload or "{}")
    except Exception: return {}

def _set_sched_pending(sess, chat_id, user_id, field, payload, anchor_profile_id):
    sess.query(PendingInput).filter_by(chat_id=str(chat_id)).filter(PendingInput.field.like("sched%")).delete()
    pend = PendingInput(profile_id=int(anchor_profile_id), chat_id=str(chat_id), user_id=str(user_id or ""), field=field, expires_at=time.time()+600, payload=json.dumps(payload))
    sess.add(pend); sess.commit(); return pend

def _sched_get_pending(sess, chat_id):
    return sess.query(PendingInput).filter_by(chat_id=str(chat_id)).filter(PendingInput.field.like("sched%")).filter(PendingInput.expires_at > time.time()).order_by(PendingInput.id.desc()).first()

def _sched_toggle_kb(profiles, marked):
    rows = []
    for pr in profiles:
        mark = "✅" if pr.id in marked else "⬜"
        rows.append([{"text": f"{mark} {pr.codigo}", "callback_data": f"adm:sched_toggle:{pr.id}"}])
    rows.append([{"text": "✅ Aplicar a marcados", "callback_data": "adm:sched_apply"}, {"text": "❌ Cancelar", "callback_data": "adm:sched_cancel"}])
    return {"inline_keyboard": rows}

def _sched_ask_pause(sess, chat_id, user_id, ids, profiles_by_id):
    names = ", ".join(profiles_by_id[i].codigo for i in ids if i in profiles_by_id)
    _set_sched_pending(sess, chat_id, user_id, "sched_pause", {"ids": ids}, ids[0])
    kb = {"inline_keyboard": [[{"text": "11:00 PM", "callback_data": "adm:sched_set_pause:23:00"}, {"text": "12:00 AM", "callback_data": "adm:sched_set_pause:00:00"}, {"text": "03:00 AM", "callback_data": "adm:sched_set_pause:03:00"}], [{"text": "❌ Sin apagado", "callback_data": "adm:sched_set_pause:"}], [{"text": "❌ Cancelar", "callback_data": "adm:sched_cancel"}]]}
    enqueue_telegram(sess, chat_id, f"⏰ <b>Hora de apagado (RD)</b> para: {esc(names)}\nElige o escribe la hora (ej. 03:30 AM)", kb)

def _sched_ask_resume(sess, chat_id, user_id, payload):
    ids = payload.get("ids", [])
    _set_sched_pending(sess, chat_id, user_id, "sched_resume", payload, ids[0] if ids else 0)
    kb = {"inline_keyboard": [[{"text": "07:00 AM", "callback_data": "adm:sched_set_resume:07:00"}, {"text": "08:00 AM", "callback_data": "adm:sched_set_resume:08:00"}, {"text": "10:00 AM", "callback_data": "adm:sched_set_resume:10:00"}], [{"text": "❌ Sin encendido", "callback_data": "adm:sched_set_resume:"}], [{"text": "❌ Cancelar", "callback_data": "adm:sched_cancel"}]]}
    enqueue_telegram(sess, chat_id, "⏰ <b>Hora de encendido (RD)</b>\nElige o escribe la hora (ej. 08:30 AM)", kb)

def _sched_finish(sess, chat_id, payload, resume_val, idem):
    ids = payload.get("ids", []); pause_val = payload.get("pause", "")
    done = []
    for pid in ids:
        pr = sess.query(Profile).filter_by(id=int(pid)).first()
        if not pr: continue
        apply_desired(sess, pr, pause_at_rd=pause_val, resume_at_rd=resume_val)
        make_command(sess, pr, "set_config", {"pause_at_rd": pr.pause_at_rd, "resume_at_rd": pr.resume_at_rd, "interval_min": pr.interval_min}, idem)
        done.append(pr.codigo)
    sess.query(PendingInput).filter_by(chat_id=str(chat_id)).filter(PendingInput.field.like("sched%")).delete()
    sess.commit()
    enqueue_telegram(sess, chat_id, f"✅ Horario aplicado a {len(done)} perfil(es): {esc(', '.join(done))}\n⏸️ Apagado: {fmt_ampm(pause_val)} | ▶️ Encendido: {fmt_ampm(resume_val)} (RD)", kb_global())

# ---------- Varios marcados: pausar / reanudar / foto / bump (mismo patrón que horarios) ----------
MULTI_ACTIONS = {
    "pause": ("⏸ Pausar varios", "pause", True),
    "resume": ("▶️ Reanudar varios", "resume", False),
    "photo": ("📸 Foto de varios", "photo", None),
    "bump": ("⚡ Bump ahora a varios", "bump_now", None),
}

def _multi_set_pending(sess, chat_id, user_id, payload, anchor_profile_id):
    sess.query(PendingInput).filter_by(chat_id=str(chat_id)).filter(PendingInput.field.like("multi%")).delete()
    pend = PendingInput(profile_id=int(anchor_profile_id), chat_id=str(chat_id), user_id=str(user_id or ""), field="multi_select", expires_at=time.time()+600, payload=json.dumps(payload))
    sess.add(pend); sess.commit(); return pend

def _multi_get_pending(sess, chat_id):
    return sess.query(PendingInput).filter_by(chat_id=str(chat_id)).filter(PendingInput.field.like("multi%")).filter(PendingInput.expires_at > time.time()).order_by(PendingInput.id.desc()).first()

def _multi_toggle_kb(profiles, marked):
    rows = []
    for pr in profiles:
        mark = "✅" if pr.id in marked else "⬜"
        rows.append([{"text": f"{mark} {pr.codigo}", "callback_data": f"adm:multi_toggle:{pr.id}"}])
    rows.append([{"text": "✅ Listo, aplicar", "callback_data": "adm:multi_apply"}, {"text": "❌ Cancelar", "callback_data": "adm:multi_cancel"}])
    return {"inline_keyboard": rows}

def _multi_menu_kb():
    return {"inline_keyboard": [
        [{"text": "⏸ Pausar varios", "callback_data": "adm:multi_start:pause"}, {"text": "▶️ Reanudar varios", "callback_data": "adm:multi_start:resume"}],
        [{"text": "📸 Foto de varios", "callback_data": "adm:multi_start:photo"}, {"text": "⚡ Bump ahora a varios", "callback_data": "adm:multi_start:bump"}],
        [{"text": "❌ Cancelar", "callback_data": "adm:multi_cancel"}]]}

def _multi_apply(sess, chat_id, payload, idem):
    action = payload.get("action", ""); ids = payload.get("ids", [])
    label, ctype, paused = MULTI_ACTIONS.get(action, ("", "", None))
    targets = [sess.query(Profile).filter_by(id=int(pid)).first() for pid in ids]
    targets = [t for t in targets if t]
    sess.query(PendingInput).filter_by(chat_id=str(chat_id)).filter(PendingInput.field.like("multi%")).delete()
    if not targets or not ctype:
        sess.commit(); enqueue_telegram(sess, chat_id, "⚠️ No se marcó ningún perfil. Nada aplicado.", kb_global()); return
    fan_out(sess, targets, ctype, {"reason": "admin_multi"}, idem, paused=paused)
    nombres = ", ".join(t.codigo for t in targets)
    extra = ""
    if len(targets) > 1:
        extra = "\n⏳ Se aplicará <b>de uno en uno</b> (~10 s entre cada uno), no todos a la vez." if paused is not None else "\n⏳ Las órdenes se entregarán <b>de una en una</b> (~10 s entre cada una)."
    enqueue_telegram(sess, chat_id, f"✅ <b>{esc(label)}</b> aplicado a {len(targets)} perfil(es): {esc(nombres)}{extra}", kb_global())

def resumen_hoy_text(sess):
    profiles = sess.query(Profile).order_by(Profile.id).all()
    if not profiles: return "📋 <b>RESUMEN DE HOY</b>\nSin perfiles todavía."
    lines = []
    for p in profiles:
        estado = "PAUSADA" if p.paused else "ACTIVA"
        icon = "🔴" if p.paused else "🟢"
        bt = p.bumps_today if p.bumps_date == rd_date() else 0
        lb = p.last_bump_at_utc
        if lb is not None and lb.tzinfo is None: lb = lb.replace(tzinfo=timezone.utc)
        lb_txt = lb.astimezone(RD_TZ).strftime("%I:%M %p") if lb else "—"
        err = _last_error_txt(p)
        err_txt = f" · 🚨 {esc(err)}" if err else " · Sin errores"
        lines.append(f"{icon} <b>{esc(p.codigo)}</b> — {estado} · Bumps hoy: {bt} · Último: {lb_txt}{err_txt}")
    return "📋 <b>RESUMEN DE HOY</b> (hora RD)\n" + "\n".join(lines)

def parse_hora(texto):
    t = texto.strip().upper(); import re
    m = re.match(r"^(\d{1,2}):(\d{2})\s*(AM|PM)?$", t)
    if not m: return None
    h = int(m.group(1)); mm = m.group(2); mer = m.group(3)
    if mer == "PM" and h < 12: h += 12
    if mer == "AM" and h == 12: h = 0
    if h > 23 or int(mm) > 59: return None
    return f"{h:02d}:{mm}"

# ---------- Webhook único (admin + renta) ----------
@app.route("/telegram/webhook", methods=["POST"])
@app.route("/telegram_webhook", methods=["POST"])
def telegram_webhook():
    if TELEGRAM_WEBHOOK_SECRET:
        if not hmac.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), TELEGRAM_WEBHOOK_SECRET):
            abort(403)
    update = request.get_json(silent=True) or {}
    sess = db()
    try:
        uid = update.get("update_id")
        if uid is not None:
            if sess.query(TelegramUpdate).filter_by(update_id=int(uid)).first():
                return jsonify({"ok": True, "dup": True})
            sess.add(TelegramUpdate(update_id=int(uid))); sess.commit()
        # Callbacks
        if "callback_query" in update:
            cb = update["callback_query"]; chat_id = str(cb.get("message", {}).get("chat", {}).get("id", ""))
            msg_id = cb.get("message", {}).get("message_id")  # fix17: para editar el panel en vez de mandar uno nuevo
            user_id = str(cb.get("from", {}).get("id", "")); data = cb.get("data", "") or ""
            # answerCallbackQuery directo (rápido, no por cola)
            if TELEGRAM_BOT_TOKEN:
                try: requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery", json={"callback_query_id": cb.get("id")}, timeout=TG_TIMEOUT)
                except Exception: pass
            is_admin = bool(ADMIN_CHAT_ID and chat_id == str(ADMIN_CHAT_ID))
            idem = f"tg:{uid}"
            # --- Admin ---
            if is_admin and data.startswith("adm:"):
                parts = data.split(":"); action = parts[1] if len(parts) > 1 else ""
                profiles = sess.query(Profile).order_by(Profile.id).all()
                if action == "ack_alarm" and len(parts) >= 4:
                    # fix21: «✅ Recibido» de la alarma repetida. Confirma la alarma
                    # abierta de ese perfil (sea el tipo que sea: si subió de nivel,
                    # el botón viejo confirma la actual) y detiene las repeticiones.
                    p = sess.query(Profile).filter_by(id=int(parts[2])).first()
                    if p:
                        if getattr(p, "alarm_unacked_type", ""):
                            _clear_alarm(p); sess.commit()
                            enqueue_telegram(sess, chat_id, f"✅ Recibido: alarma de <b>{esc(p.codigo)}</b> confirmada. Ya no se repetirá.", kb_global())
                        else:
                            enqueue_telegram(sess, chat_id, f"ℹ️ La alarma de <b>{esc(p.codigo)}</b> ya estaba cerrada.", kb_global())
                elif action == "pause_all":
                    fan_out(sess, profiles, "pause", {"reason": "admin"}, idem, paused=True)
                    enqueue_telegram(sess, chat_id, f"🔴 Pausar todas: {len(profiles)} perfil(es) se apagarán <b>de uno en uno</b> (~10 s entre cada uno). Cada perfil confirmará por heartbeat.", kb_global())
                elif action == "resume_all":
                    fan_out(sess, profiles, "resume", {"reason": "admin"}, idem, paused=False)
                    enqueue_telegram(sess, chat_id, f"🟢 Reanudar todas: {len(profiles)} perfil(es) se encenderán <b>de uno en uno</b> (~10 s entre cada uno).", kb_global())
                elif action == "status":
                    lines = [profile_status_line(p) for p in profiles] or ["Sin perfiles"]
                    enqueue_telegram(sess, chat_id, "📊 <b>ESTADO GENERAL</b>\n" + "\n".join(lines), kb_global())
                elif action == "photo" and len(parts) >= 3:
                    p = sess.query(Profile).filter_by(id=int(parts[2])).first()
                    if p:
                        make_command(sess, p, "photo", {"reason": "admin"}, idem); sess.commit()
                        enqueue_telegram(sess, chat_id, f"📸 Foto solicitada a <b>{esc(p.codigo)}</b>", kb_admin_profile(p))
                elif action == "sched_menu":
                    kb = {"inline_keyboard": [[{"text": "👤 Un perfil", "callback_data": "adm:sched_one_menu"}], [{"text": "👥 Varios perfiles", "callback_data": "adm:sched_multi_start"}], [{"text": "🌐 Todos", "callback_data": "adm:sched_all_start"}], [{"text": "❌ Cancelar", "callback_data": "adm:sched_cancel"}]]}
                    enqueue_telegram(sess, chat_id, "⏰ <b>Horarios (RD)</b>\n¿A quiénes quieres aplicar el horario?", kb)
                elif action == "sched_one_menu":
                    if not profiles: enqueue_telegram(sess, chat_id, "Sin perfiles todavía.", kb_global())
                    else:
                        kb = {"inline_keyboard": [[{"text": f"{pr.codigo} (⏸️ {fmt_ampm(pr.pause_at_rd)} | ▶️ {fmt_ampm(pr.resume_at_rd)})", "callback_data": f"adm:sched_one:{pr.id}"}] for pr in profiles]}
                        enqueue_telegram(sess, chat_id, "👤 Elige el perfil:", kb)
                elif action == "sched_one" and len(parts) >= 3:
                    p = sess.query(Profile).filter_by(id=int(parts[2])).first()
                    if p:
                        kb = {"inline_keyboard": [[{"text": "⏸️ Hora de apagado", "callback_data": f"adm:menu_pause:{p.id}"}, {"text": "▶️ Hora de encendido", "callback_data": f"adm:menu_resume:{p.id}"}]]}
                        enqueue_telegram(sess, chat_id, f"⏰ <b>{esc(p.codigo)}</b> — Apagado {fmt_ampm(p.pause_at_rd)} | Encendido {fmt_ampm(p.resume_at_rd)} (RD)", kb)
                elif action == "sched_multi_start":
                    if not profiles: enqueue_telegram(sess, chat_id, "Sin perfiles todavía.", kb_global())
                    else:
                        _set_sched_pending(sess, chat_id, user_id, "sched_select", {"ids": []}, profiles[0].id)
                        enqueue_telegram(sess, chat_id, "👥 Marca los perfiles (toca para ✅/⬜) y luego <b>Aplicar a marcados</b>:", _sched_toggle_kb(profiles, []))
                elif action == "sched_toggle" and len(parts) >= 3:
                    pend = _sched_get_pending(sess, chat_id)
                    if pend:
                        payload = _pend_payload(pend); ids = payload.get("ids", []); pid = int(parts[2])
                        ids = [i for i in ids if i != pid] if pid in ids else ids + [pid]
                        pend.payload = json.dumps({"ids": ids}); pend.expires_at = time.time()+600; sess.commit()
                        _txt = f"👥 Marcados: {len(ids)}. Toca para cambiar y luego <b>Aplicar a marcados</b>:"
                        _kb = _sched_toggle_kb(profiles, ids)
                        if not edit_telegram_message(chat_id, msg_id, _txt, _kb): enqueue_telegram(sess, chat_id, _txt, _kb)
                elif action == "sched_apply":
                    pend = _sched_get_pending(sess, chat_id)
                    ids = _pend_payload(pend).get("ids", []) if pend else []
                    if not ids: enqueue_telegram(sess, chat_id, "⚠️ Marca al menos un perfil primero.", _sched_toggle_kb(profiles, []))
                    else: _sched_ask_pause(sess, chat_id, user_id, ids, {pr.id: pr for pr in profiles})
                elif action == "sched_all_start":
                    if not profiles: enqueue_telegram(sess, chat_id, "Sin perfiles todavía.", kb_global())
                    else: _sched_ask_pause(sess, chat_id, user_id, [pr.id for pr in profiles], {pr.id: pr for pr in profiles})
                elif action == "sched_set_pause":
                    pend = _sched_get_pending(sess, chat_id)
                    if pend:
                        payload = _pend_payload(pend); payload["pause"] = ":".join(parts[2:]) if len(parts) > 2 else ""
                        _sched_ask_resume(sess, chat_id, user_id, payload)
                elif action == "sched_set_resume":
                    pend = _sched_get_pending(sess, chat_id)
                    if pend: _sched_finish(sess, chat_id, _pend_payload(pend), ":".join(parts[2:]) if len(parts) > 2 else "", idem)
                elif action == "sched_cancel":
                    sess.query(PendingInput).filter_by(chat_id=str(chat_id)).filter(PendingInput.field.like("sched%")).delete(); sess.commit()
                    enqueue_telegram(sess, chat_id, "❌ Horarios cancelado.", kb_global())
                elif action == "multi_menu":
                    enqueue_telegram(sess, chat_id, "👥 <b>Varios marcados</b>\n¿Qué quieres hacer con los perfiles que marques?", _multi_menu_kb())
                elif action == "multi_start" and len(parts) >= 3:
                    maction = parts[2]
                    if maction not in MULTI_ACTIONS: enqueue_telegram(sess, chat_id, "⚠️ Acción no válida.", kb_global())
                    elif not profiles: enqueue_telegram(sess, chat_id, "Sin perfiles todavía.", kb_global())
                    else:
                        _multi_set_pending(sess, chat_id, user_id, {"action": maction, "ids": []}, profiles[0].id)
                        enqueue_telegram(sess, chat_id, f"{MULTI_ACTIONS[maction][0]}\nMarca los perfiles (toca para ✅/⬜) y luego <b>✅ Listo, aplicar</b>:", _multi_toggle_kb(profiles, []))
                elif action == "multi_toggle" and len(parts) >= 3:
                    pend = _multi_get_pending(sess, chat_id)
                    if pend:
                        payload = _pend_payload(pend); ids = payload.get("ids", []); pid = int(parts[2])
                        ids = [i for i in ids if i != pid] if pid in ids else ids + [pid]
                        payload["ids"] = ids; pend.payload = json.dumps(payload); pend.expires_at = time.time()+600; sess.commit()
                        _txt = f"👥 Marcados: {len(ids)}. Toca para cambiar y luego <b>✅ Listo, aplicar</b>:"
                        _kb = _multi_toggle_kb(profiles, ids)
                        if not edit_telegram_message(chat_id, msg_id, _txt, _kb): enqueue_telegram(sess, chat_id, _txt, _kb)
                elif action == "multi_apply":
                    pend = _multi_get_pending(sess, chat_id)
                    if not pend: enqueue_telegram(sess, chat_id, "⚠️ No hay selección en curso. Toca 👥 Varios para empezar.", kb_global())
                    else: _multi_apply(sess, chat_id, _pend_payload(pend), idem)
                elif action == "multi_cancel":
                    sess.query(PendingInput).filter_by(chat_id=str(chat_id)).filter(PendingInput.field.like("multi%")).delete(); sess.commit()
                    enqueue_telegram(sess, chat_id, "❌ Cancelado.", kb_global())
                elif action == "resumen":
                    enqueue_telegram(sess, chat_id, resumen_hoy_text(sess), kb_global())
                elif action in ("pause", "resume", "bump", "last_bump", "menu_pause", "menu_resume", "menu_interval") and len(parts) >= 3:
                    p = sess.query(Profile).filter_by(id=int(parts[2])).first()
                    if p:
                        if action == "pause":
                            apply_desired(sess, p, paused=True); make_command(sess, p, "pause", {}, idem); sess.commit()
                            enqueue_telegram(sess, chat_id, f"🔴 <b>{esc(p.codigo)}</b> — PAUSADO", kb_admin_profile(p))
                        elif action == "resume":
                            apply_desired(sess, p, paused=False); make_command(sess, p, "resume", {}, idem); sess.commit()
                            enqueue_telegram(sess, chat_id, f"🟢 <b>{esc(p.codigo)}</b> — ACTIVO", kb_admin_profile(p))
                        elif action == "bump":
                            make_command(sess, p, "bump_now", {}, idem); sess.commit()
                            enqueue_telegram(sess, chat_id, f"⚡ Bump solicitado a <b>{esc(p.codigo)}</b>", kb_admin_profile(p))
                        elif action == "last_bump":
                            lb = p.last_bump_at_utc.astimezone(RD_TZ).strftime("%I:%M:%S %p") if p.last_bump_at_utc else "Sin registro"
                            enqueue_telegram(sess, chat_id, f"🕒 <b>{esc(p.codigo)}</b>\nÚltimo: {lb} (RD)\nBumps hoy: {p.bumps_today}", kb_admin_profile(p))
                        elif action == "menu_pause":
                            set_pending(sess, p, chat_id, user_id, "pause_at_rd")
                            kb = {"inline_keyboard": [[{"text": "11:00 PM", "callback_data": f"adm:set_pause:{p.id}:23:00"}, {"text": "12:00 AM", "callback_data": f"adm:set_pause:{p.id}:00:00"}, {"text": "03:00 AM", "callback_data": f"adm:set_pause:{p.id}:03:00"}], [{"text": "❌ Quitar", "callback_data": f"adm:set_pause:{p.id}:"}]]}
                            enqueue_telegram(sess, chat_id, f"⏰ Pausa (RD) para <b>{esc(p.codigo)}</b>: elige o escribe la hora (ej. 03:30 AM)", kb)
                        elif action == "menu_resume":
                            set_pending(sess, p, chat_id, user_id, "resume_at_rd")
                            kb = {"inline_keyboard": [[{"text": "07:00 AM", "callback_data": f"adm:set_resume:{p.id}:07:00"}, {"text": "08:00 AM", "callback_data": f"adm:set_resume:{p.id}:08:00"}, {"text": "10:00 AM", "callback_data": f"adm:set_resume:{p.id}:10:00"}], [{"text": "❌ Quitar", "callback_data": f"adm:set_resume:{p.id}:"}]]}
                            enqueue_telegram(sess, chat_id, f"⏰ Reanudar (RD) para <b>{esc(p.codigo)}</b>: elige o escribe la hora (ej. 08:30 AM)", kb)
                        elif action == "menu_interval":
                            set_pending(sess, p, chat_id, user_id, "interval_min")
                            kb = {"inline_keyboard": [[{"text": "15 min", "callback_data": f"adm:set_interval:{p.id}:15"}, {"text": "16 min", "callback_data": f"adm:set_interval:{p.id}:16"}, {"text": "20 min", "callback_data": f"adm:set_interval:{p.id}:20"}, {"text": "30 min", "callback_data": f"adm:set_interval:{p.id}:30"}]]}
                            enqueue_telegram(sess, chat_id, f"⏱️ Minutos entre bumps para <b>{esc(p.codigo)}</b>:", kb)
                elif action in ("set_pause", "set_resume", "set_interval") and len(parts) >= 3:
                    p = sess.query(Profile).filter_by(id=int(parts[2])).first()
                    if p:
                        val = ":".join(parts[3:]) if len(parts) > 3 else ""
                        if action == "set_pause": apply_desired(sess, p, pause_at_rd=val)
                        elif action == "set_resume": apply_desired(sess, p, resume_at_rd=val)
                        else: apply_desired(sess, p, interval_min=int(val or 16))
                        make_command(sess, p, "set_config", {"pause_at_rd": p.pause_at_rd, "resume_at_rd": p.resume_at_rd, "interval_min": p.interval_min}, idem); sess.commit()
                        enqueue_telegram(sess, chat_id, f"✅ <b>{esc(p.codigo)}</b> actualizado. Pausa {fmt_ampm(p.pause_at_rd)} | Reanuda {fmt_ampm(p.resume_at_rd)} | {p.interval_min} min", kb_admin_profile(p))
                return jsonify({"ok": True})
            # --- Renta (formato compatible v10) ---
            if data.startswith("renta_") or data.startswith("sop_"):
                try: pid = int(data.rsplit("_", 1)[-1])
                except Exception: return jsonify({"ok": True})
                p = sess.query(Profile).filter_by(id=pid, client_chat_id=chat_id, is_rental=True).first()
                if data.startswith("sop_"):
                    p2 = sess.query(Profile).filter_by(id=pid).first()
                    if data.startswith("sop_estafa_"):
                        enqueue_telegram(sess, chat_id, "🚨 <b>Cuidado con mensajes falsos</b>\nSi te mandan un enlace raro diciendo que es de MegaPersonals o de soporte, <b>es una estafa</b>. No pagues ni des tu clave fuera de este chat. Ante la duda, escríbenos por Ayuda.")
                        return jsonify({"ok": True})
                    motivos = {"sop_nosube_": "Mi página no está subiendo", "sop_bloqueo_": "Creo que mi post se bloqueó", "sop_editar_": "Problema editando mi página", "sop_consejos_": "Consejos para vender más", "sop_nuevo_": "Quiero rentar un anuncio nuevo más", "sop_pagar_": "Quiere pagar / renovar servicio", "sop_direccion_": "Quiere cambiar su dirección"}
                    motivo = next((v for k, v in motivos.items() if data.startswith(k)), "Solicitud de soporte")
                    enqueue_telegram(sess, chat_id, "✅ Tu solicitud fue enviada al administrador.")
                    if p2 and ADMIN_CHAT_ID: enqueue_telegram(sess, ADMIN_CHAT_ID, f"🚨 <b>ALERTA DE RENTA</b>\nMotivo: {esc(motivo)}\nCliente: {esc(p2.client_name or chat_id)}\nPerfil: <b>{esc(p2.codigo)}</b>")
                    return jsonify({"ok": True})
                if not p: return jsonify({"ok": True})
                if p.rental_expired:
                    enqueue_telegram(sess, chat_id, "🔒 Tu renta venció. Escribe a soporte para renovar."); return jsonify({"ok": True})
                if data.startswith("renta_toggle_"):
                    apply_desired(sess, p, paused=not p.paused)
                    make_command(sess, p, "pause" if p.paused else "resume", {"reason": "rental"}, idem); sess.commit(); send_rental_menu(sess, chat_id, p)
                elif data.startswith("renta_dir_"):
                    # Regla de Luis: la cliente no cambia la dirección; la hace el admin desde el panel.
                    enqueue_telegram(sess, chat_id, "📍 El cambio de dirección lo hace soporte por ti. Ya avisamos al administrador y te atiende en este chat.")
                    if ADMIN_CHAT_ID: enqueue_telegram(sess, ADMIN_CHAT_ID, f"🚨 <b>ALERTA DE RENTA</b>\nMotivo: Quiere cambiar su dirección\nCliente: {esc(p.client_name or chat_id)}\nPerfil: <b>{esc(p.codigo)}</b>")
                elif data.startswith("renta_edit_"):
                    if time.time() - float(p.last_text_edit_at or 0) < 86400:
                        left = 86400 - (time.time() - float(p.last_text_edit_at or 0))
                        enqueue_telegram(sess, chat_id, f"🔒 Edición bloqueada por 24 h. Disponible en {int(left//3600)}h {int((left%3600)//60)}m.")
                    else:
                        set_pending(sess, p, chat_id, user_id, "texto"); enqueue_telegram(sess, chat_id, "✏️ Escribe el nuevo texto (luego se bloquea 24 h):")
                elif data.startswith("renta_foto_"):
                    make_command(sess, p, "photo", {"reason": "rental"}, idem); sess.commit()
                    enqueue_telegram(sess, chat_id, "📸 Foto solicitada. En 1-2 minutos te llega la captura de tu anuncio.")
                elif data.startswith("renta_help_"):
                    kb = {"inline_keyboard": [[{"text": "💡 Consejos para vender más", "callback_data": f"sop_consejos_{p.id}"}], [{"text": "🚨 Cuidado con mensajes falsos", "callback_data": f"sop_estafa_{p.id}"}], [{"text": "🚫 Mi página no está subiendo", "callback_data": f"sop_nosube_{p.id}"}], [{"text": "🔒 Creo que mi post se bloqueó", "callback_data": f"sop_bloqueo_{p.id}"}], [{"text": "✏️ Problema editando mi página", "callback_data": f"sop_editar_{p.id}"}], [{"text": "➕ Quiero rentar un anuncio nuevo más", "callback_data": f"sop_nuevo_{p.id}"}], [{"text": "📍 Quiero cambiar mi dirección", "callback_data": f"sop_direccion_{p.id}"}], [{"text": "💚 Pagar servicio / Renovar", "callback_data": f"sop_pagar_{p.id}"}]]}
                    enqueue_telegram(sess, chat_id, "🎧 <b>Centro de Soporte</b>\n¿En qué podemos ayudarte?", kb)
                return jsonify({"ok": True})
            return jsonify({"ok": True})
        # Mensajes de texto
        if "message" in update:
            msg = update["message"]; chat_id = str(msg.get("chat", {}).get("id", "")); user_id = str(msg.get("from", {}).get("id", ""))
            texto = (msg.get("text") or "").strip(); is_admin = bool(ADMIN_CHAT_ID and chat_id == str(ADMIN_CHAT_ID))
            if texto == "/id":
                enqueue_telegram(sess, chat_id, f"🆔 El ID de este grupo es:\n<code>{esc(chat_id)}</code>"); return jsonify({"ok": True})
            # Pendiente (admin horarios o renta dirección/texto)
            pend = sess.query(PendingInput).filter_by(chat_id=chat_id).filter(PendingInput.expires_at > time.time()).order_by(PendingInput.id.desc()).first()
            if pend and texto and not texto.startswith("/") and pend.field in ("sched_pause", "sched_resume"):
                hora = parse_hora(texto)
                if hora:
                    payload = _pend_payload(pend)
                    if pend.field == "sched_pause":
                        payload["pause"] = hora; _sched_ask_resume(sess, chat_id, user_id, payload)
                    else:
                        _sched_finish(sess, chat_id, payload, hora, f"tg:{uid}")
                    return jsonify({"ok": True})
            if pend and texto and not texto.startswith("/"):
                p = sess.query(Profile).filter_by(id=pend.profile_id).first()
                if p:
                    if pend.field in ("pause_at_rd", "resume_at_rd"):
                        hora = parse_hora(texto)
                        if hora:
                            apply_desired(sess, p, **{pend.field: hora}); make_command(sess, p, "set_config", {pend.field: hora}, f"tg:{uid}"); sess.commit()
                            sess.delete(pend); sess.commit(); enqueue_telegram(sess, chat_id, f"✅ <b>{esc(p.codigo)}</b> actualizado a {fmt_ampm(hora)} (RD)", kb_admin_profile(p)); return jsonify({"ok": True})
                    elif pend.field == "interval_min" and texto.isdigit():
                        apply_desired(sess, p, interval_min=int(texto)); make_command(sess, p, "set_config", {"interval_min": int(texto)}, f"tg:{uid}"); sess.commit()
                        sess.delete(pend); sess.commit(); enqueue_telegram(sess, chat_id, f"✅ Intervalo de <b>{esc(p.codigo)}</b>: {texto} min", kb_admin_profile(p)); return jsonify({"ok": True})
                    elif pend.field == "ubicacion" and p.client_chat_id == chat_id:
                        # Regla de Luis: la dirección ya no se guarda desde el chat del cliente.
                        sess.delete(pend); sess.commit()
                        enqueue_telegram(sess, chat_id, "📍 El cambio de dirección lo hace soporte por ti. Escríbenos por 🆘 Ayuda / Soporte."); return jsonify({"ok": True})
                    elif pend.field == "texto" and p.client_chat_id == chat_id:
                        p.texto = texto; p.last_text_edit_at = time.time(); sess.delete(pend); sess.commit()
                        enqueue_telegram(sess, chat_id, "✅ Texto actualizado. Candado de 24 h activado 🔒"); send_rental_menu(sess, chat_id, p); return jsonify({"ok": True})
            if is_admin:
                profiles = sess.query(Profile).order_by(Profile.id).all()
                if texto == "⏰ Horarios":
                    kb = {"inline_keyboard": [[{"text": "👤 Un perfil", "callback_data": "adm:sched_one_menu"}], [{"text": "👥 Varios perfiles", "callback_data": "adm:sched_multi_start"}], [{"text": "🌐 Todos", "callback_data": "adm:sched_all_start"}], [{"text": "❌ Cancelar", "callback_data": "adm:sched_cancel"}]]}
                    enqueue_telegram(sess, chat_id, "⏰ <b>Horarios (RD)</b>\n¿A quiénes quieres aplicar el horario?", kb)
                elif texto == "👥 Varios":
                    enqueue_telegram(sess, chat_id, "👥 <b>Varios marcados</b>\n¿Qué quieres hacer con los perfiles que marques?", _multi_menu_kb())
                elif texto == "📋 Resumen de hoy":
                    enqueue_telegram(sess, chat_id, resumen_hoy_text(sess), kb_global())
                elif texto in ("📊 Ver Estados (🟢/🔴)", "/estado"):
                    enqueue_telegram(sess, chat_id, "📊 <b>ESTADO GENERAL</b>\n" + "\n".join(profile_status_line(p) for p in profiles), kb_global())
                elif texto == "📸 Foto de Todos":
                    fan_out(sess, profiles, "photo", {"reason": "admin"}, f"tg:{uid}"); enqueue_telegram(sess, chat_id, f"📸 Foto solicitada a {len(profiles)} perfiles, <b>de una en una</b> (~10 s entre cada una).", kb_global())
                elif texto == "⏸️ Pausar todas":
                    fan_out(sess, profiles, "pause", {"reason": "admin"}, f"tg:{uid}", paused=True); enqueue_telegram(sess, chat_id, f"🔴 Pausar todas: {len(profiles)} perfil(es) se apagarán <b>de uno en uno</b> (~10 s entre cada uno).", kb_global())
                elif texto == "▶️ Reanudar todas":
                    fan_out(sess, profiles, "resume", {"reason": "admin"}, f"tg:{uid}", paused=False); enqueue_telegram(sess, chat_id, f"🟢 Reanudar todas: {len(profiles)} perfil(es) se encenderán <b>de uno en uno</b> (~10 s entre cada uno).", kb_global())
                elif texto.split()[0].lower() in ("/panel", "/menu", "/start") if texto else False:
                    enqueue_telegram(sess, chat_id, "🎛️ <b>PANEL — SEBASTIÁN MEGA v11</b>\nUsa los botones o toca un perfil en una foto.", kb_global())
                return jsonify({"ok": True})
            # Renta
            p = sess.query(Profile).filter_by(client_chat_id=chat_id, is_rental=True).first()
            if p and texto.lower() in ("/menu", "menu", "/start"):
                send_rental_menu(sess, chat_id, p)
            return jsonify({"ok": True})
        return jsonify({"ok": True})
    finally:
        sess.close()

# ---------- Panel web (con login, cambios por POST) ----------
def login_required(fn):
    from functools import wraps
    @wraps(fn)
    def w(*a, **k):
        if not session.get("admin"): return redirect(url_for("login"))
        return fn(*a, **k)
    return w
def csrf_token():
    if "csrf" not in session: session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]
def check_csrf():
    if not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")): abort(403)

@app.route("/health")
def health(): return jsonify({"ok": True, "service": "sebastian-mega-v11", "rd": rd_now().isoformat()})

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if PANEL_PASSWORD and hmac.compare_digest(request.form.get("password", ""), PANEL_PASSWORD):
            session["admin"] = True; return redirect(url_for("index"))
        return render_page("login.html", error="Contraseña incorrecta"), 401
    return render_page("login.html", error="")

@app.route("/logout", methods=["POST"])
def logout(): session.clear(); return redirect(url_for("login"))

@app.route("/")
@login_required
def index():
    sess = db(); profiles = sess.query(Profile).order_by(Profile.id.desc()).all(); groups = sess.query(Group).all()
    offers = sess.query(RentalOffer).order_by(RentalOffer.sort.asc(), RentalOffer.days.asc(), RentalOffer.id.asc()).all()
    errors = {p.id: _last_error_txt(p) for p in profiles if _last_error_txt(p)}
    new_key = session.pop("new_api_key", ""); new_codigo = session.pop("new_codigo", ""); sess.close()
    return render_page("index.html", profiles=profiles, groups=groups, offers=offers, errors=errors, csrf=csrf_token(), new_key=new_key, new_codigo=new_codigo, rd=rd_now().strftime("%I:%M %p"), base_url=public_base_url())

@app.route("/profiles", methods=["POST"])
@app.route("/agregar", methods=["POST"])
@login_required
def create_profile():
    check_csrf(); sess = db()
    api_key = secrets.token_urlsafe(32)
    vence_raw = request.form.get("rental_expires_at", "").strip()
    vence = None
    if vence_raw:
        try: vence = datetime.fromisoformat(vence_raw).replace(tzinfo=RD_TZ).astimezone(timezone.utc)
        except Exception: vence = None
    p = Profile(dolphin_id=request.form.get("dolphin_id", "").strip(), codigo=request.form.get("codigo", "").strip() or "Perfil",
                modelo=request.form.get("modelo", "").strip(), telefono=request.form.get("telefono", "").strip(),
                ubicacion=request.form.get("ubicacion", "").strip(), texto=request.form.get("texto", "").strip(),
                foto_url=request.form.get("foto_url", "").strip(), enlace_anuncio=request.form.get("enlace_anuncio", "").strip(),
                interval_min=int(request.form.get("interval_min") or 16), pause_at_rd=request.form.get("pause_at_rd", "").strip(),
                resume_at_rd=request.form.get("resume_at_rd", "").strip(), is_rental=(request.form.get("is_rental") or request.form.get("es_renta")) == "1",
                client_chat_id=(request.form.get("client_chat_id") or request.form.get("cliente_chat_id") or "").strip(), client_name=(request.form.get("client_name") or request.form.get("cliente_nombre") or "").strip(),
                rental_expires_at=vence, api_key_hash=hash_key(api_key), next_bump_at_utc=now_utc() + timedelta(minutes=16))
    if p.dolphin_id:
        sess.add(p)
        try: sess.commit(); session["new_api_key"] = api_key; session["new_codigo"] = p.codigo
        except Exception: sess.rollback()
    sess.close(); return redirect(url_for("index"))

@app.route("/profiles/<int:pid>/toggle", methods=["POST"])
@login_required
def toggle_profile(pid):
    check_csrf(); sess = db(); p = sess.query(Profile).filter_by(id=pid).first()
    if p:
        apply_desired(sess, p, paused=not p.paused)
        make_command(sess, p, "pause" if p.paused else "resume", {"reason": "panel"}, f"panel:{pid}:{int(time.time())}"); sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/schedules/apply", methods=["POST"])
@login_required
def apply_schedule():
    check_csrf(); sess = db()
    if request.form.get("all_profiles") == "1":
        targets = sess.query(Profile).all()
    else:
        ids = [int(x) for x in request.form.getlist("profile_ids") if str(x).isdigit()]
        targets = sess.query(Profile).filter(Profile.id.in_(ids)).all() if ids else []
    clear = request.form.get("clear_schedule") == "1"
    pause_val = "" if clear else request.form.get("pause_at_rd", "").strip()
    resume_val = "" if clear else request.form.get("resume_at_rd", "").strip()
    for pr in targets:
        apply_desired(sess, pr, pause_at_rd=pause_val, resume_at_rd=resume_val)
        make_command(sess, pr, "set_config", {"pause_at_rd": pr.pause_at_rd, "resume_at_rd": pr.resume_at_rd, "interval_min": pr.interval_min}, f"panel:{int(time.time())}")
    sess.commit(); sess.close(); return redirect(url_for("index"))

@app.route("/profiles/<int:pid>/photo", methods=["POST"])
@login_required
def photo_profile(pid):
    check_csrf(); sess = db(); p = sess.query(Profile).filter_by(id=pid).first()
    if p: make_command(sess, p, "photo", {"reason": "panel"}, f"panel:{int(time.time())}"); sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/profiles/<int:pid>/delete", methods=["POST"])
@login_required
def delete_profile(pid):
    check_csrf(); sess = db(); p = sess.query(Profile).filter_by(id=pid).first()
    if p: sess.query(Command).filter_by(profile_id=pid).delete(); sess.query(ProfileGroup).filter_by(profile_id=pid).delete(); sess.delete(p); sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/profiles/<int:pid>/edit", methods=["POST"])
@login_required
def edit_profile(pid):
    check_csrf(); sess = db(); p = sess.query(Profile).filter_by(id=pid).first()
    if p:
        p.ubicacion = request.form.get("ubicacion", p.ubicacion); p.texto = request.form.get("texto", p.texto)
        p.telefono = request.form.get("telefono", p.telefono); p.modelo = request.form.get("modelo", p.modelo)
        apply_desired(sess, p, interval_min=int(request.form.get("interval_min") or p.interval_min),
                      pause_at_rd=request.form.get("pause_at_rd", p.pause_at_rd), resume_at_rd=request.form.get("resume_at_rd", p.resume_at_rd))
        vence_raw = request.form.get("rental_expires_at", "").strip()
        if vence_raw:
            try: p.rental_expires_at = datetime.fromisoformat(vence_raw).replace(tzinfo=RD_TZ).astimezone(timezone.utc); p.rental_expired = False
            except Exception: pass
        p.is_rental = request.form.get("is_rental") == "1"; p.client_chat_id = request.form.get("client_chat_id", p.client_chat_id); p.client_name = request.form.get("client_name", p.client_name)
        if "foto_url" in request.form: p.foto_url = request.form.get("foto_url", "").strip()
        if "enlace_anuncio" in request.form: p.enlace_anuncio = request.form.get("enlace_anuncio", "").strip()
        make_command(sess, p, "set_config", {"pause_at_rd": p.pause_at_rd, "resume_at_rd": p.resume_at_rd, "interval_min": p.interval_min}, f"panel-edit:{pid}:{int(time.time())}"); sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/profiles/<int:pid>/regen-key", methods=["POST"])
@login_required
def regen_key(pid):
    check_csrf(); sess = db(); p = sess.query(Profile).filter_by(id=pid).first()
    if p:
        api_key = secrets.token_urlsafe(32); p.api_key_hash = hash_key(api_key); sess.commit()
        session["new_api_key"] = api_key; session["new_codigo"] = p.codigo
    sess.close(); return redirect(url_for("index"))

@app.route("/profiles/<int:pid>/client-link", methods=["POST"])
@login_required
def client_link(pid):
    # Enlace directo de la cliente (sin Telegram): genera la llave secreta si falta
    # o la regenera con regen=1 (el enlace viejo deja de servir). Solo perfiles de renta.
    check_csrf(); sess = db(); p = sess.query(Profile).filter_by(id=pid).first()
    if p and p.is_rental:
        if not (p.client_token or "").strip() or request.form.get("regen") == "1":
            p.client_token = secrets.token_urlsafe(24); sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/groups", methods=["POST"])
@login_required
def create_group():
    check_csrf(); sess = db(); nombre = request.form.get("nombre", "").strip()
    if nombre:
        try: sess.add(Group(nombre=nombre)); sess.commit()
        except Exception: sess.rollback()
    sess.close(); return redirect(url_for("index"))

def _offer_from_form():
    try: days = int(request.form.get("days") or 0)
    except Exception: days = 0
    try: price = float(request.form.get("price") or 0)
    except Exception: price = 0.0
    try: sort = int(request.form.get("sort") or 0)
    except Exception: sort = 0
    return days, price, request.form.get("label", "").strip(), request.form.get("is_offer") == "1", request.form.get("active") == "1", sort

@app.route("/offers", methods=["POST"])
@login_required
def create_offer():
    check_csrf(); sess = db()
    days, price, label, is_offer, active, sort = _offer_from_form()
    if days > 0 and price >= 0:
        sess.add(RentalOffer(days=days, price=price, label=label, is_offer=is_offer, active=active, sort=sort)); sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/offers/<int:oid>/edit", methods=["POST"])
@login_required
def edit_offer(oid):
    check_csrf(); sess = db(); o = sess.query(RentalOffer).filter_by(id=oid).first()
    if o:
        days, price, label, is_offer, active, sort = _offer_from_form()
        if days > 0 and price >= 0:
            o.days = days; o.price = price; o.label = label; o.is_offer = is_offer; o.active = active; o.sort = sort; sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/offers/<int:oid>/toggle", methods=["POST"])
@login_required
def toggle_offer(oid):
    check_csrf(); sess = db(); o = sess.query(RentalOffer).filter_by(id=oid).first()
    if o: o.active = not o.active; sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/offers/<int:oid>/delete", methods=["POST"])
@login_required
def delete_offer(oid):
    check_csrf(); sess = db(); o = sess.query(RentalOffer).filter_by(id=oid).first()
    if o: sess.delete(o); sess.commit()
    sess.close(); return redirect(url_for("index"))

@app.route("/internal/tick", methods=["POST"])
def internal_tick():
    if INTERNAL_SECRET and not hmac.compare_digest(request.headers.get("X-Internal-Secret", ""), INTERNAL_SECRET): abort(403)
    sess = db(); changed = tick(sess); sess.close(); return jsonify({"ok": True, "changed": changed})

# ---------- API extensión v11 ----------
def auth_profile(sess):
    dolphin_id = request.headers.get("X-Dolphin-Id") or (request.get_json(silent=True) or {}).get("dolphin_id") or request.form.get("dolphin_id") or ""
    key = request.headers.get("X-Profile-Key") or ""
    if not dolphin_id or not key: return None
    p = sess.query(Profile).filter_by(dolphin_id=str(dolphin_id)).first()
    if not p or not p.api_key_hash or not hmac.compare_digest(hash_key(key), p.api_key_hash): return None
    return p

def desired_payload(p):
    return {"codigo": p.codigo, "paused": bool(p.paused), "interval_min": p.interval_min, "pause_at_rd": p.pause_at_rd,
            "resume_at_rd": p.resume_at_rd, "next_bump_at_utc": p.next_bump_at_utc.isoformat() if p.next_bump_at_utc else None,
            "ubicacion": p.ubicacion, "texto": p.texto, "telefono": p.telefono, "is_rental": bool(p.is_rental), "rental_expired": bool(p.rental_expired)}

@app.route("/api/v1/heartbeat", methods=["POST"])
def api_heartbeat():
    sess = db(); p = auth_profile(sess)
    if not p: sess.close(); return jsonify({"ok": False, "error": "auth"}), 401
    tick(sess)
    p.last_seen_at = now_utc()
    # fix18: solo entregar órdenes cuyo turno ya llegó (deliver_after <= ahora).
    _now = now_utc()
    _pend = sess.query(Command).filter_by(profile_id=p.id, status="pending").order_by(Command.id).all()
    cmds = []
    for c in _pend:
        _da = getattr(c, "deliver_after", None)
        if _da is not None:
            if _da.tzinfo is None: _da = _da.replace(tzinfo=timezone.utc)
            if _da > _now: continue  # aún no es su turno en el escalón
        cmds.append(c)
        if len(cmds) >= 20: break
    out = []
    for c in cmds:
        c.attempts += 1; out.append({"id": c.id, "type": c.type, "payload": json.loads(c.payload or "{}"), "idempotency_key": c.idempotency_key})
    sess.commit(); payload = {"ok": True, "desired": desired_payload(p), "commands": out, "server_rd": rd_now().isoformat()}
    sess.close(); return jsonify(payload)

@app.route("/api/v1/commands/<int:cid>/ack", methods=["POST"])
def api_ack(cid):
    sess = db(); p = auth_profile(sess)
    if not p: sess.close(); return jsonify({"ok": False}), 401
    c = sess.query(Command).filter_by(id=cid, profile_id=p.id).first()
    if not c: sess.close(); return jsonify({"ok": False}), 404
    body = request.get_json(silent=True) or {}
    c.status = "acked" if body.get("ok", True) else "failed"; c.acked_at = now_utc(); c.ack_detail = str(body.get("detail", ""))[:500]
    sess.commit(); sess.close(); return jsonify({"ok": True})

@app.route("/api/v1/set-paused", methods=["POST"])
def api_set_paused():
    sess = db(); p = auth_profile(sess)
    if not p: sess.close(); return jsonify({"ok": False}), 401
    body = request.get_json(silent=True) or {}; apply_desired(sess, p, paused=bool(body.get("paused"))); sess.commit()
    out = desired_payload(p); sess.close(); return jsonify({"ok": True, "desired": out})

def _download_photo(url):
    try:
        r = requests.get(url, timeout=10, stream=True, headers={"User-Agent": "Mozilla/5.0"})
        ctype = (r.headers.get("Content-Type") or "").lower()
        if r.ok and ("image" in ctype or url.lower().split("?")[0].endswith((".jpg", ".jpeg", ".png", ".webp"))):
            data = r.raw.read(10 * 1024 * 1024 + 1, decode_content=True)
            if 0 < len(data) <= 10 * 1024 * 1024:
                ext = ".png" if "png" in ctype else ".jpg"
                path = os.path.join(UPLOAD_DIR, f"{secrets.token_hex(12)}{ext}")
                with open(path, "wb") as fh: fh.write(data)
                return path
    except Exception:
        pass
    return ""

def _photo_from_ad_page(page_url):
    # Busca la foto principal del anuncio (og:image) en la página pública del anuncio.
    # Devuelve (ruta_local_descargada, url_og_image); cualquiera puede venir vacía.
    try:
        r = requests.get(page_url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        if not r.ok: return "", ""
        html = r.text[:2 * 1024 * 1024]
        import re as _re
        m = _re.search(r'property=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']', html) or _re.search(r'content=["\']([^"\']+)["\'][^>]*property=["\']og:image["\']', html)
        if m:
            from urllib.parse import urljoin
            og_url = urljoin(page_url, m.group(1))
            return _download_photo(og_url), og_url
    except Exception:
        pass
    return "", ""

def _save_last_photo(p, src_path):
    """Guarda una COPIA de la última foto resuelta del anuncio (last_<id>.<ext> en
    UPLOAD_DIR) para la tarjeta CURRENT POST de la Mini App. Es copia y no el archivo
    original porque el worker de Telegram borra el photo_path tras enviarlo.
    Nunca debe romper el reporte: cualquier fallo se ignora."""
    try:
        if not src_path or not os.path.exists(src_path) or os.path.getsize(src_path) <= 0:
            return
        ext = os.path.splitext(src_path)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"): ext = ".jpg"
        dest = os.path.join(UPLOAD_DIR, f"last_{p.id}{ext}")
        if os.path.abspath(src_path) != os.path.abspath(dest):
            shutil.copyfile(src_path, dest)
        # Si cambió la extensión, borra la copia anterior para no dejar huérfanos.
        old = (p.last_photo_path or "").strip()
        if old and old != dest and os.path.exists(old):
            try: os.remove(old)
            except Exception: pass
        p.last_photo_path = dest
    except Exception:
        pass

@app.route("/api/v1/report-bump", methods=["POST"])
def api_report_bump():
    sess = db(); p = auth_profile(sess)
    if not p: sess.close(); return jsonify({"ok": False}), 401
    kind = request.form.get("kind", "bump")  # bump|photo
    if kind == "bump" and p.last_bump_at_utc is not None:
        _lb = p.last_bump_at_utc if p.last_bump_at_utc.tzinfo else p.last_bump_at_utc.replace(tzinfo=timezone.utc)
        if (now_utc() - _lb).total_seconds() < 120:
            sess.close(); return jsonify({"ok": True, "dedup": True})  # reporte repetido: no duplicar
    # La foto que trae el reporte es la foto actual del anuncio: se guarda en el
    # perfil para que la tarjeta CURRENT POST de la Mini App la muestre sola.
    _rep_foto = (request.form.get("foto_url") or "").strip()
    if _rep_foto.startswith(("http://", "https://")):
        p.foto_url = _rep_foto
    photo_path = ""
    f = request.files.get("captura") or request.files.get("photo")
    uploaded_path = ""
    if f and f.filename:
        ext = os.path.splitext(f.filename)[1][:10] or ".jpg"; uploaded_path = os.path.join(UPLOAD_DIR, f"{secrets.token_hex(12)}{ext}"); f.save(uploaded_path)
    # Foto limpia del anuncio (como v10), en orden: URL que manda la extensión ->
    # URL foto guardada en el perfil (panel) -> foto principal de la página del anuncio.
    for _cand in [(request.form.get("foto_url") or "").strip(), (p.foto_url or "").strip()]:
        if _cand.startswith(("http://", "https://")):
            photo_path = _download_photo(_cand)
            if photo_path: break
    if not photo_path and (p.enlace_anuncio or "").strip().startswith(("http://", "https://")):
        photo_path, _og_url = _photo_from_ad_page(p.enlace_anuncio.strip())
        # Si la foto vino de og:image y el perfil no tenía foto_url, se guarda la URL
        # (respaldo de la tarjeta si algún día falta la copia local).
        if _og_url and not (p.foto_url or "").strip():
            p.foto_url = _og_url
    if not photo_path:
        photo_path = uploaded_path
    # Copia local de la última foto resuelta (de cualquier fuente) para la tarjeta
    # CURRENT POST: la Mini App la sirve desde este servidor, sin depender de que
    # la URL externa cargue en el teléfono de la cliente.
    if photo_path:
        _save_last_photo(p, photo_path)
    if kind == "bump":
        today = rd_date()
        if p.bumps_date != today: p.bumps_date = today; p.bumps_today = 0
        p.bumps_today += 1; p.bumps_total += 1; p.last_bump_at_utc = now_utc(); p.last_seen_at = now_utc()
        p.silence_alerted = False  # volvió a bumpear: el aviso de silencio se rearma
        _clear_alarm(p)  # fix21: volvió a bumpear: la alarma sin confirmar se limpia sola
        p.next_bump_at_utc = now_utc() + timedelta(minutes=int(p.interval_min or 16))
    sess.commit()
    destino = p.client_chat_id if (p.is_rental and p.client_chat_id) else ADMIN_CHAT_ID
    hora = rd_now().strftime("%I:%M:%S %p")
    prox_txt = "Detenido" if p.paused else (p.next_bump_at_utc.astimezone(RD_TZ).strftime("%I:%M %p") if p.next_bump_at_utc else "—")
    caption = (f"📸 <b>{'Bump exitoso' if kind=='bump' else 'Foto de tu anuncio'}</b>\n\n📞 <b>Número:</b> {esc(p.telefono or 'N/A')}\n🆔 <b>Código:</b> {esc(p.codigo)}\n"
               f"📍 <b>Ciudad:</b> {esc(p.ubicacion or 'N/A')}\n{'🔴' if p.paused else '🟢'} <b>Estado:</b> {'PAUSADA' if p.paused else 'ACTIVA'}\n"
               f"⏰ <b>Horario (RD):</b> Pausa {fmt_ampm(p.pause_at_rd)} | Reanuda {fmt_ampm(p.resume_at_rd)}\n"
               f"🕒 <b>Hora (RD):</b> {hora} | <b>Próx:</b> {prox_txt}\n📊 <b>Bumps hoy:</b> {p.bumps_today} | <b>Total:</b> {p.bumps_total}")
    kb = None if (p.is_rental and destino == p.client_chat_id) else kb_admin_profile(p)
    if p.is_rental and destino == p.client_chat_id:
        vence = p.rental_expires_at.astimezone(RD_TZ).strftime("%d/%m/%Y") if p.rental_expires_at else "Consultar"
        prox = p.next_bump_at_utc.astimezone(RD_TZ).strftime("%I:%M %p") if p.next_bump_at_utc else "—"
        caption += f"\n⏳ <b>Vence renta:</b> {vence}\n🔥 <b>Próximo bump:</b> {prox} (RD)"
    if kind == "photo" and not photo_path:
        caption += "\n📷 Sin imagen: no se pudo obtener la foto del anuncio ni capturar la pantalla."
    # Diagnóstico: si la foto que se manda es la captura (no la limpia), mostrar qué imágenes vio la extensión.
    _dbg = (request.form.get("debug_imgs") or "").strip()
    if _dbg and not (request.form.get("foto_url") or "").strip():
        caption += f"\n🔎 Imágenes en la página: {esc(_dbg[:350])}"
    enqueue_telegram(sess, destino, text=caption, reply_markup=kb, photo_path=photo_path, caption=caption)
    sess.close(); return jsonify({"ok": True})

# ---------- Alarma de errores (la extensión detecta, el servidor avisa) ----------
ERROR_LABELS = {
    "sesion_cerrada": "Sesión cerrada (hay que iniciar sesión)",
    "mantenimiento": "Sitio en mantenimiento",
    "cuenta_bloqueada": "Cuenta bloqueada por el sitio",
    "aviso_amarillo": "Aviso amarillo sin corregir",
    "pagina_pegada": "Página pegada (no aparece BUMP TO TOP)",
    "bloqueo_sitio": "El sitio rechaza el bump una y otra vez (límite 15 min)",
}
ERROR_DEDUPE_SEC = 1800  # mismo perfil + mismo tipo en menos de 30 min: no repetir el aviso

def _last_error_txt(p):
    """Texto corto del último error del perfil (para resumen y panel), o '' si no hay."""
    et = getattr(p, "last_error_type", "") or ""
    if not et: return ""
    hora = ""
    at = getattr(p, "last_error_at", None)
    if at is not None:
        if at.tzinfo is None: at = at.replace(tzinfo=timezone.utc)
        hora = at.astimezone(RD_TZ).strftime("%d/%m %I:%M %p")
    return f"{ERROR_LABELS.get(et, et)}" + (f" · {hora} RD" if hora else "")

@app.route("/api/v1/report-error", methods=["POST"])
def api_report_error():
    sess = db(); p = auth_profile(sess)
    if not p: sess.close(); return jsonify({"ok": False, "error": "auth"}), 401
    body = request.get_json(silent=True) or {}
    etype = str(body.get("error_type", "")).strip()
    if etype not in ERROR_LABELS:
        sess.close(); return jsonify({"ok": False, "error": "tipo_invalido"}), 400
    now = now_utc()
    # Dedupe: mismo perfil + mismo tipo con aviso en los últimos 30 min -> guardar
    # el error (hora fresca) pero NO encolar otro aviso.
    last_alert = getattr(p, "last_error_alert_at", None)
    if last_alert is not None and last_alert.tzinfo is None:
        last_alert = last_alert.replace(tzinfo=timezone.utc)
    same_recent = (getattr(p, "last_error_type", "") == etype and last_alert is not None
                   and (now - last_alert).total_seconds() < ERROR_DEDUPE_SEC)
    p.last_error_type = etype; p.last_error_at = now; p.last_seen_at = now
    alerted = False
    # fix21: cuenta_bloqueada y aviso_amarillo usan la alarma repetida hasta
    # confirmar (con parada de emergencia si es baneo). Los demás tipos siguen
    # con el aviso único de siempre (dedupe 30 min), sin cambios.
    if etype in ALARM_REPEAT_TYPES:
        cur = getattr(p, "alarm_unacked_type", "") or ""
        # Evento nuevo = no había alarma abierta, o el tipo nuevo es MÁS grave
        # que la abierta (amarillo -> baneo). Si es el mismo tipo, es el mismo
        # evento: el repetidor de tick() sigue avisando y la parada de
        # emergencia NO se vuelve a disparar. Si es menos grave, se mantiene
        # la alarma mayor abierta.
        new_event = (not cur) or (ALARM_SEVERITY[etype] > ALARM_SEVERITY.get(cur, 0))
        if new_event:
            p.alarm_unacked_type = etype; p.alarm_unacked_at = now; p.alarm_last_repeat_at = now
            p.last_error_alert_at = now; alerted = True
            stopped = 0
            if etype == "cuenta_bloqueada":
                stopped = _emergency_stop_all(sess, p)
            # La alarma va SOLO al chat admin, nunca al cliente de renta.
            if ADMIN_CHAT_ID:
                enqueue_telegram(sess, ADMIN_CHAT_ID, _alarm_text(p, etype, stopped=stopped), _alarm_kb(p, etype))
        sess.commit(); sess.close(); return jsonify({"ok": True, "alerted": alerted})
    if not same_recent:
        p.last_error_alert_at = now; alerted = True
        # El aviso va SOLO al chat admin, nunca al cliente de renta.
        if ADMIN_CHAT_ID:
            enqueue_telegram(sess, ADMIN_CHAT_ID, f"🚨 <b>{esc(p.codigo)}</b> — {ERROR_LABELS[etype]} ({rd_now().strftime('%I:%M %p')} RD)")
    sess.commit(); sess.close(); return jsonify({"ok": True, "alerted": alerted})

# Compatibilidad mínima con rutas v10 (sin auth -> ahora exigen clave)
@app.route("/api/perfil/<dolphin_id>", methods=["GET"])
def api_perfil_legacy(dolphin_id):
    sess = db(); request.environ["HTTP_X_DOLPHIN_ID"] = dolphin_id
    # reutiliza auth por header X-Profile-Key
    key = request.headers.get("X-Profile-Key", ""); p = sess.query(Profile).filter_by(dolphin_id=dolphin_id).first()
    if not p or not key or not hmac.compare_digest(hash_key(key), p.api_key_hash or ""): sess.close(); return jsonify({"ok": False, "error": "auth"}), 401
    out = {"ok": True, **desired_payload(p), "dolphin_id": p.dolphin_id, "modelo": p.modelo, "foto_url": p.foto_url, "estado": "PAUSADA" if p.paused else "ACTIVA"}
    sess.close(); return jsonify(out)

# ---------- Mini App de renta (Web App de Telegram, estética MegaPersonals) ----------
def validate_init_data(init_data):
    """Valida el initData de Telegram WebApp con HMAC-SHA256 (doc oficial de Telegram).
    Devuelve {"user": {...}, "auth_date": int} o None si no es válido."""
    if not init_data or not TELEGRAM_BOT_TOKEN: return None
    try:
        from urllib.parse import parse_qsl
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        recv_hash = pairs.pop("hash", "")
        if not recv_hash: return None
        dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        secret = hmac.new(b"WebAppData", TELEGRAM_BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, recv_hash): return None
        auth_date = int(pairs.get("auth_date", "0") or 0)
        if auth_date and time.time() - auth_date > 7 * 86400: return None
        user = json.loads(pairs.get("user", "{}") or "{}")
        if not user.get("id"): return None
        return {"user": user, "auth_date": auth_date}
    except Exception:
        return None

def rental_from_init_data(sess, allow_query=False):
    """Autentica al cliente por initData y devuelve (perfil, None) o (None, respuesta_error).
    Aislamiento: el perfil se busca SOLO por el user.id firmado por Telegram; nunca se
    acepta un profile_id enviado por el cliente.
    allow_query=True (solo el endpoint de foto): también acepta init_data por query
    string, porque una etiqueta <img> no puede mandar headers."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if not init_data and allow_query:
        init_data = request.args.get("init_data", "") or ""
    if not init_data:
        body = request.get_json(silent=True) or {}
        init_data = body.get("init_data", "") or ""
    data = validate_init_data(init_data)
    if not data:
        return None, (jsonify({"ok": False, "error": "sin_autorizacion", "message": "Ábrelo desde el bot de Telegram."}), 401)
    p = sess.query(Profile).filter_by(client_chat_id=str(data["user"]["id"]), is_rental=True).first()
    if not p:
        return None, (jsonify({"ok": False, "error": "sin_perfil", "message": "No tienes un anuncio de renta activo. Escribe a soporte."}), 403)
    return p, None

def rental_from_token(sess, allow_query=False):
    """Autentica a la cliente por su enlace secreto (llave por perfil de renta).
    Devuelve (perfil, None) si el token es válido, (None, respuesta_error) si vino
    un token inválido, o (None, None) si no vino ningún token (se intenta initData).
    allow_query=True (solo el endpoint de foto): también acepta client_token por
    query string, porque una etiqueta <img> no puede mandar headers."""
    token = request.headers.get("X-Client-Token", "") or ""
    if not token and allow_query:
        token = request.args.get("client_token", "") or ""
    if not token:
        return None, None
    p = sess.query(Profile).filter_by(client_token=token, is_rental=True).first()
    if not p or not hmac.compare_digest((p.client_token or ""), token):
        return None, (jsonify({"ok": False, "error": "enlace_invalido", "message": "Enlace no válido. Pide uno nuevo a soporte."}), 401)
    return p, None

def rental_auth(sess, allow_query=False):
    """Dos caminos de autenticación para /renta/api/*: el enlace secreto (token)
    o el initData de Telegram. En ambos casos el perfil sale SOLO de la
    autenticación; nunca se acepta un profile_id enviado por la cliente."""
    p, err = rental_from_token(sess, allow_query=allow_query)
    if p or err: return p, err
    return rental_from_init_data(sess, allow_query=allow_query)

def fmt_price(v):
    try: v = float(v or 0)
    except Exception: v = 0.0
    return f"${int(v)}" if v == int(v) else f"${v:.2f}"

def offers_payload(sess):
    if sess is None: return []
    rows = sess.query(RentalOffer).filter_by(active=True).order_by(RentalOffer.sort.asc(), RentalOffer.days.asc(), RentalOffer.id.asc()).all()
    out = []
    for o in rows:
        per = round(float(o.price or 0) / o.days, 1) if o.days else 0
        out.append({"id": o.id, "days": int(o.days or 0), "price": float(o.price or 0),
                    "price_fmt": fmt_price(o.price), "label": o.label or "",
                    "is_offer": bool(o.is_offer), "per_day": per,
                    "per_day_fmt": (fmt_price(per) + "/día") if per else ""})
    return out

def rental_status_payload(p, sess=None):
    now = time.time()
    def lock_left(ts): return max(0.0, 86400 - (now - float(ts or 0)))
    exp = p.rental_expires_at
    if exp is not None and exp.tzinfo is None: exp = exp.replace(tzinfo=timezone.utc)
    vence = exp.astimezone(RD_TZ).strftime("%A %d/%m/%Y %I:%M %p") if exp else "Consultar con soporte"
    vence_corto = exp.astimezone(RD_TZ).strftime("%d/%m") if exp else ""
    faltan = ""
    if exp:
        seg = int((exp - now_utc()).total_seconds())
        if seg > 0: faltan = f"{seg//86400}d {seg%86400//3600}h"
    prox = p.next_bump_at_utc.astimezone(RD_TZ).strftime("%I:%M %p") if (p.next_bump_at_utc and not p.paused) else "—"
    lt = lock_left(p.last_text_edit_at)
    def _ms(dt):  # epoch ms UTC para las cuentas regresivas en vivo de la Mini App
        if not dt: return None
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    _lp = (getattr(p, "last_photo_path", "") or "").strip()
    _has_photo = bool(_lp) and os.path.exists(_lp) and os.path.getsize(_lp) > 0
    _photo_ts = int(os.path.getmtime(_lp)) if _has_photo else 0
    return {"ok": True, "codigo": p.codigo,
            "estado": "VENCIDO" if p.rental_expired else ("PAUSADO" if p.paused else "ACTIVO"),
            "paused": bool(p.paused), "rental_expired": bool(p.rental_expired),
            "ubicacion": p.ubicacion or "", "texto": p.texto or "",
            "vence": vence, "vence_corto": vence_corto, "faltan": faltan,
            "proximo_bump": prox, "bumps_hoy": p.bumps_today or 0,
            "next_bump_at_ms": _ms(p.next_bump_at_utc), "vence_at_ms": _ms(exp), "last_bump_at_ms": _ms(p.last_bump_at_utc),
            "foto_url": p.foto_url or "", "has_photo": _has_photo, "photo_ts": _photo_ts,
            "edit_texto_disponible": lt <= 0, "edit_texto_faltan_h": round(lt / 3600, 1) if lt > 0 else 0,
            "offers": offers_payload(sess)}

def _renta_expired_block(p):
    if p.rental_expired:
        return jsonify({"ok": False, "error": "renta_vencida", "message": "🔒 Tu renta venció. Toca PAGAR SERVICIO para renovar."}), 403
    return None

def _renta_admin_alert(sess, p, motivo):
    if ADMIN_CHAT_ID:
        enqueue_telegram(sess, ADMIN_CHAT_ID, f"🚨 <b>ALERTA DE RENTA</b>\nMotivo: {esc(motivo)}\nCliente: {esc(p.client_name or p.client_chat_id)}\nPerfil: <b>{esc(p.codigo)}</b>")

def _renta_pay_alert(sess, p, offer):
    if ADMIN_CHAT_ID:
        enqueue_telegram(sess, ADMIN_CHAT_ID, f"💚 Cliente {esc(p.client_name or p.client_chat_id)} ({esc(p.codigo)}) quiere renovar: {int(offer.days or 0)} días por {fmt_price(offer.price)}")

RENTA_APP_HTML = """<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mi anuncio — MegaPersonals</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*{box-sizing:border-box}body{margin:0;font-family:Arial,Helvetica,sans-serif;background:#fdf2f8}
.wrap{max-width:420px;margin:0 auto;background:#fdf2f8;min-height:100vh}
.head{background:linear-gradient(135deg,#ec4899,#a855f7);color:#fff;text-align:center;padding:14px 8px;font-size:24px;font-weight:900;letter-spacing:1px;text-shadow:1px 1px 2px rgba(0,0,0,.35)}
.body{padding:12px}
.row{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
.cur{font-weight:900;color:#9d174d;font-size:16px}
.badge{background:#f59e0b;color:#fff;font-weight:900;font-size:13px;padding:5px 12px;border-radius:999px}
.foto{background:linear-gradient(160deg,#fbcfe8,#e9d5ff);border:2px dashed #ec4899;border-radius:12px;min-height:130px;display:flex;align-items:center;justify-content:center;color:#9d174d;font-weight:700;font-size:15px;text-align:center;overflow:hidden}
.foto img{width:100%;display:block}
.estado{text-align:center;color:#831843;font-size:14px;margin:8px 0;font-weight:700}
.bumpbox{background:#fff;border:1px solid #f9a8d4;border-radius:12px;text-align:center;padding:10px;margin:10px 0;color:#9d174d}
.b1{font-size:13px;font-weight:700}.b2{font-size:28px;font-weight:900}.b3{font-size:13px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.btn{border:none;border-radius:10px;padding:16px 4px;font-size:16px;font-weight:900;color:#fff;cursor:pointer;width:100%}
.btn:disabled{opacity:.45}
.red{background:#dc2626}.blue{background:#2563eb}.orange{background:#ea580c}.pink{background:#db2777}.green{background:#16a34a}.purple{background:#7c3aed}
.wide{margin-top:8px}
.foto-btn{background:#fff;color:#db2777;border:2px solid #db2777}
.row2{display:flex;gap:8px;margin-top:8px}.row2 .btn{flex:1;padding:13px 4px;font-size:14px}
.note{text-align:center;color:#9d174d;font-size:12px;margin-top:10px}
.panel{background:#fff;border:1px solid #f9a8d4;border-radius:12px;padding:12px;margin-top:12px}
.panel h3{margin:0 0 8px;color:#9d174d}
.panel label{display:block;font-size:13px;font-weight:700;color:#831843;margin-top:10px}
.panel textarea,.panel input{width:100%;padding:10px;border:1px solid #f9a8d4;border-radius:8px;font-size:15px;margin-top:4px}
.sup{background:#fdf2f8;color:#9d174d;border:1px solid #f9a8d4;padding:12px 8px;font-size:14px;margin-top:8px;text-align:left}
.offer{background:#fff;color:#9d174d;border:2px solid #ec4899;margin-top:10px;text-align:center;position:relative;padding:18px 8px 14px}
.offer-t{display:block;font-size:21px;font-weight:900}
.offer-s{display:block;font-size:13px;font-weight:700;color:#831843;margin-top:3px}
.offer-badge{position:absolute;top:-10px;right:10px;background:#f59e0b;color:#fff;font-size:11px;font-weight:900;padding:3px 10px;border-radius:999px}
.msg{border-radius:10px;padding:12px;margin-top:12px;font-size:15px;text-align:center;font-weight:700}
.msg.ok{background:#dcfce7;color:#166534}.msg.err{background:#fee2e2;color:#991b1b}
.vencido{background:#fee2e2;color:#991b1b;border-radius:10px;padding:12px;text-align:center;font-weight:700;margin-bottom:10px}
.sinbot{max-width:420px;margin:40px auto;background:#fff;border:2px solid #ec4899;border-radius:16px;padding:24px;text-align:center;color:#9d174d;font-size:18px;font-weight:700}
.sinbot small{display:block;margin-top:8px;font-size:14px;font-weight:400}
</style></head>
<body>
<div id="sinbot" class="sinbot" style="display:none">📲 Ábrelo desde el bot de Telegram<small>Abre tu chat con el bot y toca «📋 Abrir mi anuncio».</small></div>
<div id="app" style="display:none"><div class="wrap">
  <div class="head">MegaPersonals</div>
  <div class="body">
    <div id="vencido" class="vencido" style="display:none">🔒 Tu renta venció. Toca <b>PAGAR SERVICIO</b> para renovar.</div>
    <div class="row"><span class="cur">CURRENT POST</span><span class="badge" id="venceBadge">VENCE</span></div>
    <div class="foto" id="fotoBox"><span id="fotoTxt">Foto de tu anuncio</span><img id="fotoImg" style="display:none" alt=""></div>
    <div class="estado" id="estadoTxt"></div>
    <div class="estado" id="venceTxt"></div>
    <div class="estado" id="ultimoBump"></div>
    <div class="bumpbox"><div class="b1">PRÓXIMO BUMP</div><div class="b2" id="proxBump">—</div><div class="b3" id="bumpsHoy"></div></div>
    <div class="grid">
      <button class="btn red" id="btnEdit">EDIT POST</button>
      <button class="btn blue" id="btnNew">🔒 WRITE NEW</button>
      <button class="btn orange" id="btnRemove">🔒 REMOVE POST</button>
      <button class="btn blue" id="btnBump">BUMP TO TOP</button>
    </div>
    <button class="btn pink wide" id="btnToggle">PAUSAR ANUNCIO</button>
    <button class="btn foto-btn wide" id="btnFoto">📸 VER FOTO DE MI ANUNCIO</button>
    <div class="row2">
      <button class="btn green" id="btnPay">PAGAR SERVICIO</button>
      <button class="btn purple" id="btnHelp">AYUDA</button>
    </div>
    <div class="note">Fotos y borrado bloqueados por seguridad</div>
    <div id="editPanel" class="panel" style="display:none">
      <h3>Editar mi anuncio</h3>
      <label>Texto del anuncio <span id="lockTexto"></span></label>
      <textarea id="txtTexto" rows="4"></textarea>
      <button class="btn pink wide" id="btnSaveTexto">GUARDAR TEXTO</button>
      <label>Dirección / Ciudad (solo lectura)</label>
      <div id="dirTxt" style="padding:10px;border:1px solid #f9a8d4;border-radius:8px;font-size:15px;margin-top:4px;background:#fdf2f8"></div>
      <button class="btn purple wide" id="btnPedirDir">📍 PEDIR CAMBIO DE DIRECCIÓN</button>
      <div style="font-size:12px;color:#831843;margin-top:4px">El cambio de dirección lo hace soporte por ti. Toca el botón y te atendemos en el chat.</div>
    </div>
    <div id="helpPanel" class="panel" style="display:none">
      <h3>Centro de Soporte</h3>
      <button class="btn sup" data-motivo="consejos">💡 Consejos para vender más</button>
      <button class="btn sup" data-motivo="estafa">🚨 Cuidado con mensajes falsos</button>
      <button class="btn sup" data-motivo="nosube">🚫 Mi página no está subiendo</button>
      <button class="btn sup" data-motivo="bloqueo">🔒 Creo que mi post se bloqueó</button>
      <button class="btn sup" data-motivo="editar">✏️ Problema editando mi página</button>
      <button class="btn sup" data-motivo="nuevo">➕ Quiero rentar un anuncio nuevo más</button>
      <button class="btn sup" data-motivo="direccion">📍 Quiero cambiar mi dirección</button>
    </div>
    <div id="payPanel" class="panel" style="display:none">
      <h3>RENOVAR / PAGAR</h3>
      <div id="payHint" style="font-size:13px;color:#831843">Elige una opción y te contactamos en este chat para el pago.</div>
      <div id="offersList"></div>
      <button class="btn sup" id="btnPaySupport">💬 Hablar con soporte</button>
    </div>
    <div id="msg" class="msg" style="display:none"></div>
  </div>
</div></div>
<script>
var tg = (window.Telegram && window.Telegram.WebApp) ? window.Telegram.WebApp : null;
var initData = tg ? (tg.initData || "") : "";
var clientToken = __CLIENT_TOKEN_JSON__;  // modo web: llave del enlace directo (sin Telegram)
if (tg) { try { tg.ready(); tg.expand(); } catch (e) {} }
function $(id) { return document.getElementById(id); }
function showMsg(t, ok) { var m = $("msg"); m.style.display = "block"; m.textContent = t; m.className = "msg " + (ok ? "ok" : "err"); try { m.scrollIntoView({behavior: "smooth", block: "center"}); } catch (e) {} }
function api(path, body) {
  return fetch(path, {method: "POST", headers: {"Content-Type": "application/json", "X-Telegram-Init-Data": initData, "X-Client-Token": clientToken}, body: JSON.stringify(body || {})})
    .then(function (r) { return r.json().then(function (j) { return {status: r.status, j: j}; }); });
}
var ST = null;
var bumpTarget = 0, venceTarget = 0, lastBumpTarget = 0, lastZeroRefresh = 0;
function fmtCuenta(ms) {
  var s = Math.max(0, Math.floor(ms / 1000));
  var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), ss = s % 60;
  var mm = (m < 10 ? "0" : "") + m, sss = (ss < 10 ? "0" : "") + ss;
  return h > 0 ? (h + ":" + mm + ":" + sss) : (mm + ":" + sss);
}
function tickClocks() {
  if (!ST) return;
  var now = Date.now();
  if (ST.rental_expired) { $("proxBump").textContent = "—"; }
  else if (ST.paused) { $("proxBump").textContent = "PAUSADO"; }
  else if (bumpTarget) {
    var left = bumpTarget - now;
    if (left <= 0) {
      $("proxBump").textContent = "00:00";
      if (now - lastZeroRefresh > 15000) { lastZeroRefresh = now; loadStatus(true); }
    } else { $("proxBump").textContent = fmtCuenta(left); }
  } else { $("proxBump").textContent = "—"; }
  if (venceTarget) {
    var vl = venceTarget - now;
    if (vl <= 0) { $("venceTxt").textContent = "🔒 VENCIDO"; }
    else {
      var s = Math.floor(vl / 1000);
      $("venceTxt").textContent = "⏳ Tu renta vence en: " + Math.floor(s / 86400) + "d " + Math.floor(s % 86400 / 3600) + "h " + Math.floor(s % 3600 / 60) + "m " + (s % 60) + "s";
    }
  } else { $("venceTxt").textContent = ""; }
  if (lastBumpTarget) {
    var seg = Math.max(0, Math.floor((now - lastBumpTarget) / 1000));
    if (seg < 60) $("ultimoBump").textContent = "✅ Último bump: hace menos de 1 min";
    else if (seg < 3600) $("ultimoBump").textContent = "✅ Último bump: hace " + Math.floor(seg / 60) + " min";
    else if (seg < 86400) $("ultimoBump").textContent = "✅ Último bump: hace " + Math.floor(seg / 3600) + " h " + Math.floor(seg % 3600 / 60) + " min";
    else $("ultimoBump").textContent = "✅ Último bump: hace " + Math.floor(seg / 86400) + " d";
  } else { $("ultimoBump").textContent = ""; }
}
setInterval(tickClocks, 1000);
setInterval(function () { loadStatus(true); }, 30000);
document.addEventListener("visibilitychange", function () { if (!document.hidden) loadStatus(true); });
function setFoto(st) {
  // Tarjeta CURRENT POST: primero la copia local que sirve este servidor
  // (/renta/api/photo, con cache-buster para refrescar tras cada bump);
  // respaldo: la URL externa guardada; si no hay ninguna, el recuadro.
  var im = $("fotoImg"), src = "";
  if (st.has_photo) src = "/renta/api/photo?" + (clientToken ? "client_token=" + encodeURIComponent(clientToken) : "init_data=" + encodeURIComponent(initData)) + "&v=" + (st.photo_ts || "");
  else if (st.foto_url) src = st.foto_url;
  if (src) {
    if (im.getAttribute("data-src") !== src) { im.setAttribute("data-src", src); im.src = src; }
    im.style.display = "block"; $("fotoTxt").style.display = "none";
  } else { im.style.display = "none"; $("fotoTxt").style.display = "block"; }
}
$("fotoImg").onerror = function () {
  // Si la copia local falla, intenta la URL externa; si también falla, el recuadro.
  if (ST && ST.foto_url && this.getAttribute("data-src") !== ST.foto_url) { this.setAttribute("data-src", ST.foto_url); this.src = ST.foto_url; }
  else { this.style.display = "none"; $("fotoTxt").style.display = "block"; }
};
function render(st) {
  ST = st;
  $("venceBadge").textContent = st.vence_corto ? ("VENCE: " + st.vence_corto) : "VENCE";
  setFoto(st);
  var estado = st.estado === "ACTIVO" ? "🟢 ACTIVO" : (st.estado === "PAUSADO" ? "🔴 PAUSADO" : "🔒 VENCIDO");
  $("estadoTxt").textContent = estado + " · " + (st.ubicacion || "Sin ubicación") + " · Vence: " + st.vence;
  bumpTarget = st.next_bump_at_ms || 0; venceTarget = st.vence_at_ms || 0; lastBumpTarget = st.last_bump_at_ms || 0; tickClocks();
  $("bumpsHoy").textContent = "Bumps hoy: " + st.bumps_hoy + (st.proximo_bump && st.proximo_bump !== "—" ? " · Próximo: " + st.proximo_bump + " (RD)" : "") + (clientToken ? "" : " · Te avisamos en el chat cuando suba");
  var tb = $("btnToggle");
  if (st.paused) { tb.textContent = "ENCENDER ANUNCIO"; tb.className = "btn green wide"; }
  else { tb.textContent = "PAUSAR ANUNCIO"; tb.className = "btn pink wide"; }
  $("vencido").style.display = st.rental_expired ? "block" : "none";
  ["btnEdit", "btnBump", "btnToggle", "btnFoto"].forEach(function (id) { $(id).disabled = !!st.rental_expired; });
  $("txtTexto").value = st.texto || "";
  $("dirTxt").textContent = st.ubicacion || "Sin ubicación";
  $("lockTexto").textContent = st.edit_texto_disponible ? "(disponible)" : "(🔒 disponible en " + st.edit_texto_faltan_h + " h)";
  $("btnSaveTexto").disabled = !st.edit_texto_disponible;
  var ol = $("offersList"); ol.innerHTML = "";
  (st.offers || []).forEach(function (o) {
    var b = document.createElement("button"); b.className = "btn offer";
    var t = document.createElement("span"); t.className = "offer-t";
    t.textContent = o.days + " DÍAS — " + o.price_fmt; b.appendChild(t);
    if (o.is_offer) { var bd = document.createElement("span"); bd.className = "offer-badge"; bd.textContent = "OFERTA"; b.appendChild(bd); }
    var sub = []; if (o.label) sub.push(o.label); if (o.per_day_fmt) sub.push(o.per_day_fmt);
    if (sub.length) { var d = document.createElement("span"); d.className = "offer-s"; d.textContent = sub.join(" · "); b.appendChild(d); }
    b.onclick = function () { act("/renta/api/pay", {offer_id: o.id}); };
    ol.appendChild(b);
  });
}
function loadStatus(silent) {
  return api("/renta/api/status").then(function (res) {
    if (res.j && res.j.ok) render(res.j);
    else if (!silent) showMsg((res.j && res.j.message) || "No se pudo cargar tu anuncio.", false);
  }).catch(function () { if (!silent) showMsg("Sin conexión. Inténtalo otra vez.", false); });
}
function act(path, body) {
  return api(path, body).then(function (res) {
    var j = res.j || {};
    if (j.ok) { if (j.estado) render(j); else loadStatus(); showMsg(j.message || "✅ Listo.", true); }
    else showMsg(j.message || "Algo salió mal. Inténtalo otra vez.", false);
  }).catch(function () { showMsg("Sin conexión. Inténtalo otra vez.", false); });
}
$("btnToggle").onclick = function () { act(ST && ST.paused ? "/renta/api/resume" : "/renta/api/pause"); };
$("btnBump").onclick = function () { act("/renta/api/bump"); };
$("btnFoto").onclick = function () { act("/renta/api/foto"); };
$("btnPay").onclick = function () {
  if (ST && ST.offers && ST.offers.length) { var p = $("payPanel"); p.style.display = p.style.display === "none" ? "block" : "none"; try { p.scrollIntoView({behavior: "smooth", block: "center"}); } catch (e) {} }
  else act("/renta/api/pay");
};
$("btnPaySupport").onclick = function () { act("/renta/api/support", {motivo: "pagar"}); };
$("btnNew").onclick = function () { showMsg("🔒 Bloqueado por seguridad: esta opción no está disponible. Si necesitas ayuda, toca AYUDA.", false); };
$("btnRemove").onclick = function () { showMsg("🔒 Bloqueado por seguridad: no puedes borrar tu anuncio desde aquí. Si necesitas ayuda, toca AYUDA.", false); };
$("btnEdit").onclick = function () { var p = $("editPanel"); p.style.display = p.style.display === "none" ? "block" : "none"; };
$("btnHelp").onclick = function () { var p = $("helpPanel"); p.style.display = p.style.display === "none" ? "block" : "none"; };
$("btnSaveTexto").onclick = function () { act("/renta/api/edit_text", {texto: $("txtTexto").value}); };
$("btnPedirDir").onclick = function () { act("/renta/api/support", {motivo: "direccion"}); };
Array.prototype.forEach.call(document.querySelectorAll(".sup"), function (b) {
  b.onclick = function () { act("/renta/api/support", {motivo: b.getAttribute("data-motivo")}); };
});
if (clientToken) $("payHint").textContent = "Elige una opción y te contactamos para el pago.";
if (!initData && !clientToken) { $("sinbot").style.display = "block"; }
else { $("app").style.display = "block"; loadStatus(); }
</script>
</body></html>
"""

@app.route("/renta/app")
def renta_app():
    return RENTA_APP_HTML.replace("__CLIENT_TOKEN_JSON__", json.dumps("")), 200, {"Content-Type": "text/html; charset=utf-8"}

ENLACE_INVALIDO_HTML = ("<!doctype html><html lang=\"es\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>Enlace no válido</title>"
    "<style>body{margin:0;font-family:Arial,Helvetica,sans-serif;background:#fdf2f8}"
    ".sinbot{max-width:420px;margin:40px auto;background:#fff;border:2px solid #ec4899;border-radius:16px;padding:24px;text-align:center;color:#9d174d;font-size:18px;font-weight:700}"
    ".sinbot small{display:block;margin-top:8px;font-size:14px;font-weight:400}</style></head>"
    "<body><div class=\"sinbot\">🔗 Enlace no válido<small>Este enlace ya no sirve. Pide uno nuevo a soporte.</small></div></body></html>")

@app.route("/cliente/<token>")
def cliente_page(token):
    """Tarjeta de la cliente como página web normal (sin Telegram): la misma
    pantalla de /renta/app, pero autenticada con la llave secreta del enlace."""
    sess = db()
    p = sess.query(Profile).filter_by(client_token=token, is_rental=True).first() if token else None
    ok = bool(p) and hmac.compare_digest((p.client_token or ""), token)
    sess.close()
    if not ok:
        return ENLACE_INVALIDO_HTML, 404, {"Content-Type": "text/html; charset=utf-8"}
    return RENTA_APP_HTML.replace("__CLIENT_TOKEN_JSON__", json.dumps(token)), 200, {"Content-Type": "text/html; charset=utf-8"}

@app.route("/renta/api/status", methods=["POST"])
def renta_api_status():
    sess = db(); p, err = rental_auth(sess)
    if err: sess.close(); return err
    out = rental_status_payload(p, sess); sess.close(); return jsonify(out)

@app.route("/renta/api/photo", methods=["GET"])
def renta_api_photo():
    """Sirve la copia local de la última foto del anuncio (tarjeta CURRENT POST).
    Misma autenticación que el resto de /renta/api/* (initData de Telegram o la
    llave del enlace directo); acepta la credencial por query porque la etiqueta
    <img> no puede mandar headers. Cada cliente solo puede ver la foto de SU
    perfil (el perfil sale de la autenticación, nunca de un id enviado por ella)."""
    sess = db(); p, err = rental_auth(sess, allow_query=True)
    if err: sess.close(); return err
    path = (getattr(p, "last_photo_path", "") or "").strip()
    sess.close()
    if not path or not os.path.exists(path) or os.path.getsize(path) <= 0:
        return jsonify({"ok": False, "error": "sin_foto", "message": "Todavía no hay foto guardada de tu anuncio."}), 404
    ext = os.path.splitext(path)[1].lower()
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
    resp = send_file(path, mimetype=mime)
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp

@app.route("/renta/api/pause", methods=["POST"])
def renta_api_pause():
    sess = db(); p, err = rental_auth(sess)
    if err: sess.close(); return err
    b = _renta_expired_block(p)
    if b: sess.close(); return b
    apply_desired(sess, p, paused=True)
    make_command(sess, p, "pause", {"reason": "rental_app"}, f"rentaapp:{int(time.time()*1000)}")
    sess.commit(); out = rental_status_payload(p, sess); out["message"] = "⏸️ Anuncio pausado."; sess.close(); return jsonify(out)

@app.route("/renta/api/resume", methods=["POST"])
def renta_api_resume():
    sess = db(); p, err = rental_auth(sess)
    if err: sess.close(); return err
    b = _renta_expired_block(p)
    if b: sess.close(); return b
    apply_desired(sess, p, paused=False)
    make_command(sess, p, "resume", {"reason": "rental_app"}, f"rentaapp:{int(time.time()*1000)}")
    sess.commit(); out = rental_status_payload(p, sess); out["message"] = "▶️ Anuncio encendido."; sess.close(); return jsonify(out)

@app.route("/renta/api/bump", methods=["POST"])
def renta_api_bump():
    sess = db(); p, err = rental_auth(sess)
    if err: sess.close(); return err
    b = _renta_expired_block(p)
    if b: sess.close(); return b
    if p.paused:
        sess.close(); return jsonify({"ok": False, "error": "pausado", "message": "Tu anuncio está pausado. Toca ENCENDER ANUNCIO primero."}), 409
    make_command(sess, p, "bump_now", {"reason": "rental_app"}, f"rentaapp:{int(time.time()*1000)}")
    sess.commit(); out = rental_status_payload(p, sess); out["message"] = "⚡ Bump solicitado. Te avisamos en el chat cuando suba."; sess.close(); return jsonify(out)

@app.route("/renta/api/foto", methods=["POST"])
def renta_api_foto():
    sess = db(); p, err = rental_auth(sess)
    if err: sess.close(); return err
    b = _renta_expired_block(p)
    if b: sess.close(); return b
    make_command(sess, p, "photo", {"reason": "rental_app"}, f"rentaapp:{int(time.time()*1000)}")
    sess.commit(); out = rental_status_payload(p, sess); out["message"] = "📸 Foto solicitada. En 1-2 minutos te llega a este chat."; sess.close(); return jsonify(out)

@app.route("/renta/api/edit_text", methods=["POST"])
def renta_api_edit_text():
    sess = db(); p, err = rental_auth(sess)
    if err: sess.close(); return err
    b = _renta_expired_block(p)
    if b: sess.close(); return b
    nuevo = str((request.get_json(silent=True) or {}).get("texto", "")).strip()
    if not nuevo:
        sess.close(); return jsonify({"ok": False, "error": "vacio", "message": "Escribe el nuevo texto."}), 400
    left = 86400 - (time.time() - float(p.last_text_edit_at or 0))
    if left > 0:
        sess.close(); return jsonify({"ok": False, "error": "candado_24h", "message": f"🔒 Edición bloqueada por 24 h. Disponible en {int(left//3600)}h {int((left%3600)//60)}m.", "faltan_h": round(left / 3600, 1)}), 429
    p.texto = nuevo; p.last_text_edit_at = time.time(); sess.commit()
    out = rental_status_payload(p, sess); out["message"] = "✅ Texto actualizado. Candado de 24 h activado 🔒"; sess.close(); return jsonify(out)

@app.route("/renta/api/change_city", methods=["POST"])
def renta_api_change_city():
    # Regla de Luis: la cliente no cambia la dirección; lo hace el admin desde el panel.
    return jsonify({"ok": False, "error": "bloqueado", "message": "🔒 El cambio de dirección lo hace soporte. Toca AYUDA y te atendemos."}), 403

@app.route("/renta/api/pay", methods=["POST"])
def renta_api_pay():
    sess = db(); p, err = rental_auth(sess)
    if err: sess.close(); return err
    body = request.get_json(silent=True) or {}
    offer_id = body.get("offer_id")
    if offer_id is not None:
        try: offer_id = int(offer_id)
        except Exception: offer_id = -1
        offer = sess.query(RentalOffer).filter_by(id=offer_id, active=True).first()
        if not offer:
            sess.close(); return jsonify({"ok": False, "error": "oferta_invalida", "message": "Esa oferta ya no está disponible. Elige otra o toca Hablar con soporte."}), 400
        _renta_pay_alert(sess, p, offer); sess.commit(); sess.close()
        return jsonify({"ok": True, "message": "✅ Recibido. Te contactamos en este chat para el pago."})
    _renta_admin_alert(sess, p, "Quiere pagar / renovar servicio"); sess.commit(); sess.close()
    return jsonify({"ok": True, "message": "✅ Solicitud enviada. El administrador te atiende en este chat para renovar."})

@app.route("/renta/api/write_new", methods=["POST"])
def renta_api_write_new():
    # Regla de Luis: WRITE NEW es solo estética (🔒). No crea, no borra, no alerta.
    return jsonify({"ok": False, "error": "bloqueado", "message": "🔒 Bloqueado por seguridad: esta opción no está disponible."}), 403

SOP_MOTIVOS_APP = {"consejos": "Consejos para vender más", "nosube": "Mi página no está subiendo",
                   "bloqueo": "Creo que mi post se bloqueó", "editar": "Problema editando mi página",
                   "nuevo": "Quiere rentar un anuncio nuevo más", "pagar": "Quiere pagar / renovar servicio",
                   "direccion": "Quiere cambiar su dirección"}
ESTAFA_TXT_APP = "🚨 Cuidado con mensajes falsos\nSi te mandan un enlace raro diciendo que es de MegaPersonals o de soporte, es una estafa. No pagues ni des tu clave fuera de este chat. Ante la duda, escríbenos por Ayuda."

@app.route("/renta/api/support", methods=["POST"])
def renta_api_support():
    sess = db(); p, err = rental_auth(sess)
    if err: sess.close(); return err
    motivo = str((request.get_json(silent=True) or {}).get("motivo", "")).strip()
    if motivo == "estafa":
        sess.close(); return jsonify({"ok": True, "message": ESTAFA_TXT_APP})
    texto_motivo = SOP_MOTIVOS_APP.get(motivo, "Solicitud de soporte")
    _renta_admin_alert(sess, p, texto_motivo); sess.commit(); sess.close()
    return jsonify({"ok": True, "message": "✅ Tu solicitud fue enviada al administrador."})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
