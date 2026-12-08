import os
import io
import json
import math
import time
import secrets
import httpx
import openpyxl
from datetime import datetime, date, timedelta
from urllib.parse import quote_plus, urlparse
from fastapi import FastAPI, Request, Form, Depends
from fastapi.responses import RedirectResponse, JSONResponse, StreamingResponse, HTMLResponse
from fastapi.exceptions import HTTPException
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware
from dotenv import load_dotenv

from database import (
    get_db, init_db, SessionLocal,
    Persona, PersonaRol, Usuario, ProcesoEspiritual,
    EtapaHistorial, Seguimiento, AuditLog, Egreso, CATEGORIAS_EGRESO,
    ESTADOS_MATRICULA, ESTADOS_ENCUENTRO, ahora_lima, hoy_lima,
    componentes_nota, calcular_nota_oficial,
    Salon, Matricula, ConceptoPago, Abono, HistorialSalon, Nota,
    Celula, ReporteCelula, AsistenteCelula,
    ReunionLideres, AsistenciaLider,
    GrupoEncuentro, InscripcionEncuentro, PagoEncuentro,
    AsistenciaCulto, Evento,
    AreaServicio, ItemPlantillaArea, AsignacionCulto, ChecklistItemCulto,
    PendienteMatricula,
    NotaSemana, ExamenMes, RegistroDevocional, Diezmo,
    Culto, Ofrenda, SiembraCocina,
    LiderG12,
    ROLES, ETAPAS, ETAPAS_DISPLAY, CONCEPTOS_NIVEL,
    saldo_matricula, calcular_nota_final, nota_devocional,
)
from auth import (
    hashear_pin, verificar_pin, pin_inicial, pin_valido_nuevo,
    login_bloqueado, registrar_fallo, limpiar_fallos,
    get_session_user, login_session, logout_session,
    redirect_login, check_auth, require_admin, require_roles,
    require_staff, es_staff,
)

load_dotenv()

app = FastAPI(title="Sistema Iglesia")

if os.path.isdir("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")

templates = Jinja2Templates(directory="templates")
templates.env.filters["enumerate"] = enumerate


@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    u = get_session_user(request)
    if not u:
        return RedirectResponse(url="/login", status_code=303)
    return HTMLResponse(content=f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8"/><title>Página no encontrada</title>
<script src="https://cdn.tailwindcss.com"></script></head>
<body class="min-h-screen bg-amber-50 flex items-center justify-center">
  <div class="text-center p-10">
    <div style="font-size:64px">🔍</div>
    <h1 style="font-size:28px;font-weight:800;color:#1A160E;margin:16px 0 8px">Página no encontrada</h1>
    <p style="color:#8B7A5A;font-size:14px;margin-bottom:28px">Esta sección no existe o no tienes acceso.</p>
    <a href="/dashboard" style="background:linear-gradient(135deg,#D4A820,#A07818);color:#fff;font-weight:700;border-radius:10px;padding:12px 24px;text-decoration:none;font-size:14px">← Volver al dashboard</a>
  </div>
</body></html>""", status_code=404)


_db_ready = False

@app.on_event("startup")
def startup():
    global _db_ready
    import time
    for attempt in range(5):
        try:
            init_db()
            _db_ready = True
            print("[startup] DB OK")
            return
        except Exception as e:
            print(f"[startup] DB attempt {attempt+1}/5 failed: {e}")
            if attempt < 4:
                time.sleep(3)
    print("[startup] DB init could not complete — will retry on first request")


@app.middleware("http")
async def ensure_db(request, call_next):
    global _db_ready
    if not _db_ready:
        try:
            init_db()
            _db_ready = True
        except Exception as e:
            print(f"[middleware] DB init retry failed: {e}")
    return await call_next(request)


_PIN_EXEMPT = {"/cambiar-pin", "/login", "/logout", "/health"}
_REFRESCO_SEG = 60


def _refrescar_sesion(request) -> bool:
    """Relee roles y estado desde la BD para que quitar un rol o desactivar
    a alguien tenga efecto sin esperar a que expire la cookie. False = sesión inválida."""
    u = request.session.get("usuario")
    if not u or time.time() - u.get("refrescado", 0) < _REFRESCO_SEG:
        return True
    db = SessionLocal()
    try:
        p = db.get(Persona, u.get("persona_id"))
        if not p or not p.activo or not p.usuario:
            return False
        u["roles"] = p.lista_roles()
        u["nombre"] = p.nombre_completo
        u["dni"] = p.dni
        u["debe_cambiar_pin"] = bool(p.usuario.debe_cambiar_pin)
        u["refrescado"] = time.time()
        request.session["usuario"] = u
        return True
    finally:
        db.close()


@app.middleware("http")
async def session_guard(request, call_next):
    path = request.url.path
    if path.startswith("/static") or path == "/health":
        return await call_next(request)
    if not _refrescar_sesion(request):
        request.session.clear()
        return RedirectResponse(url="/login", status_code=303)
    u = request.session.get("usuario")
    if u and u.get("debe_cambiar_pin") and path not in _PIN_EXEMPT:
        if path.startswith("/api"):
            return JSONResponse({"ok": False, "error": "Debes cambiar tu PIN primero."}, status_code=403)
        return RedirectResponse(url="/cambiar-pin", status_code=303)
    return await call_next(request)


@app.middleware("http")
async def origin_check(request, call_next):
    """Protección CSRF: un POST debe venir de este mismo sitio."""
    if request.method == "POST":
        origen = request.headers.get("origin") or request.headers.get("referer")
        if origen:
            host_origen = urlparse(origen).netloc
            if host_origen and host_origen != request.headers.get("host", ""):
                return JSONResponse({"ok": False, "error": "Origen no permitido."}, status_code=403)
    return await call_next(request)


_SECRET_KEY = os.getenv("SECRET_KEY", "")
if not _SECRET_KEY:
    # Sin clave fija las sesiones se invalidan al reiniciar, pero nunca se usa
    # una clave conocida con la que alguien pueda fabricar una cookie de admin.
    print("[seguridad] SECRET_KEY no configurada: usando una clave aleatoria temporal.")
    _SECRET_KEY = secrets.token_hex(32)

# Registrado al final: Starlette ejecuta primero el último middleware añadido,
# y los middlewares de arriba necesitan request.session ya disponible.
app.add_middleware(
    SessionMiddleware,
    secret_key=_SECRET_KEY,
    max_age=12 * 3600,
    https_only=bool(os.getenv("RENDER")),
    same_site="lax",
)


@app.get("/health")
async def health():
    return {"ok": True}


@app.exception_handler(500)
async def error_handler(request: Request, exc):
    print(f"[error] {request.method} {request.url.path}: {exc!r}")
    return HTMLResponse(content="""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8"/><meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Algo salió mal</title></head>
<body style="font-family:system-ui;background:#F7F5F0;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0">
  <div style="text-align:center;padding:32px">
    <div style="font-size:56px">⚠️</div>
    <h1 style="font-size:22px;color:#1A160E">Algo salió mal</h1>
    <p style="color:#8B7A5A;font-size:14px">Intenta de nuevo. Si el problema sigue, avisa al administrador.</p>
    <a href="/dashboard" style="color:#8B6914;font-weight:700">Volver al inicio</a>
  </div>
</body></html>""", status_code=500)




@app.get("/admin/sync-db")
async def admin_sync_db(request: Request, db: Session = Depends(get_db)):
    u, redir = require_admin(request)
    if redir:
        return redir
    global _db_ready
    try:
        init_db()
        _db_ready = True
        # Sincronizar líderes G12 desde roles
        creados = 0
        for pr in db.query(PersonaRol).filter(PersonaRol.rol.in_(["lider_g1", "lider_g2"])).all():
            ya = db.query(LiderG12).filter(LiderG12.persona_id == pr.persona_id).first()
            if not ya:
                gen = 1 if pr.rol == "lider_g1" else 2
                db.add(LiderG12(persona_id=pr.persona_id, generacion=gen, activo=True))
                creados += 1
        db.commit()
        return JSONResponse({"ok": True, "message": f"DB sincronizada. {creados} líderes G12 registrados."})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ── helpers de template ───────────────────────────────────────────────────────
def ctx(request: Request, **kwargs):
    u = get_session_user(request)
    kwargs.setdefault("msg", request.query_params.get("ok"))
    kwargs.setdefault("error", request.query_params.get("error"))
    return {"request": request, "session_user": u, "ROLES": ROLES,
            "ETAPAS_DISPLAY": ETAPAS_DISPLAY, "es_staff": es_staff(u), **kwargs}


def _redir(url: str, ok: str | None = None, error: str | None = None) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if ok:
        url += f"{sep}ok={quote_plus(ok)}"
    elif error:
        url += f"{sep}error={quote_plus(error)}"
    return RedirectResponse(url=url, status_code=303)


def _persona_actual(db: Session, u: dict) -> Persona | None:
    return db.get(Persona, u["persona_id"]) if u else None


def _uid(u: dict | None) -> int | None:
    return u.get("persona_id") if u else None


def _audit(db: Session, u: dict | None, accion: str, entidad: str = "", entidad_id=None, detalle: str = ""):
    db.add(AuditLog(persona_id=_uid(u), accion=accion, entidad=entidad,
                    entidad_id=entidad_id, detalle=detalle[:2000]))


def _monto(valor) -> float | None:
    """Monto positivo y finito con 2 decimales, o None si no es válido."""
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v <= 0 or v > 1_000_000:
        return None
    return round(v, 2)


def _fecha(valor: str, defecto: date | None = None) -> date | None:
    try:
        return date.fromisoformat(valor) if valor else defecto
    except ValueError:
        return defecto


def _nota(valor) -> float | None:
    """Nota 0-20 o None."""
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and 0 <= v <= 20 else None


def _cambiar_etapa(db: Session, persona: Persona, etapa: str, u: dict | None, motivo: str = ""):
    if etapa not in ETAPAS:
        return
    anterior = persona.proceso.etapa if persona.proceso else ""
    if anterior == etapa:
        return
    if not persona.proceso:
        db.add(ProcesoEspiritual(persona_id=persona.id, etapa=etapa, fecha_inicio_etapa=ahora_lima()))
    else:
        persona.proceso.etapa = etapa
        persona.proceso.fecha_inicio_etapa = ahora_lima()
    db.add(EtapaHistorial(persona_id=persona.id, etapa_anterior=anterior, etapa=etapa,
                          motivo=motivo[:200], registrado_por_id=_uid(u)))


def _es_admin(u: dict) -> bool:
    return "admin" in u.get("roles", [])


def _puede_salon(u: dict, salon: Salon | None, devocional: bool = False) -> bool:
    """Admin ve todo; el maestro solo sus salones; el encargado devocional todos (solo devocional)."""
    if not salon:
        return False
    if _es_admin(u):
        return True
    if devocional and "encargado_devocional" in u["roles"]:
        return True
    return "maestro" in u["roles"] and salon.maestro_id == u["persona_id"]


def _matricula_permitida(db: Session, u: dict, matricula_id: int) -> Matricula | None:
    m = db.get(Matricula, matricula_id)
    return m if m and _puede_salon(u, m.salon) else None


def _sync_nota_final(db: Session, m: Matricula):
    """Guarda la nota oficial en Nota.nota_final para exportes y vistas antiguas."""
    if not m.nota:
        m.nota = Nota(matricula_id=m.id)
        db.add(m.nota)
    m.nota.nota_final = calcular_nota_oficial(m)


def _red_ids(db: Session, persona_id: int) -> set[int]:
    """IDs de un líder y de toda su red G12 hacia abajo."""
    hijos: dict[int, list[int]] = {}
    for l in db.query(LiderG12).filter(LiderG12.activo == True).all():
        if l.supervisor_id:
            hijos.setdefault(l.supervisor_id, []).append(l.persona_id)
    red, pendientes = set(), [persona_id]
    while pendientes:
        pid = pendientes.pop()
        if pid in red:
            continue
        red.add(pid)
        pendientes.extend(hijos.get(pid, []))
    return red


def _sync_lider_g12(db: Session, persona: Persona, roles: list[str]):
    """Mantiene LiderG12 coherente con los roles lider_g1 / lider_g2."""
    gen = 1 if "lider_g1" in roles else (2 if "lider_g2" in roles else None)
    reg = db.query(LiderG12).filter(LiderG12.persona_id == persona.id).first()
    if gen:
        if reg:
            reg.activo = True
            reg.generacion = gen
        else:
            db.add(LiderG12(persona_id=persona.id, generacion=gen, activo=True))
    elif reg:
        reg.activo = False


def _crear_matricula(db: Session, persona: Persona, salon: Salon, u: dict | None,
                     saldo_anterior: float = 0.0, motivo: str = "Matrícula inicial") -> Matricula:
    m = Matricula(persona_id=persona.id, salon_id=salon.id, estado="activo", fecha_ingreso=ahora_lima())
    db.add(m); db.flush()
    for c in CONCEPTOS_NIVEL:
        db.add(ConceptoPago(matricula_id=m.id, **c))
    if saldo_anterior and saldo_anterior > 0:
        db.add(ConceptoPago(matricula_id=m.id, concepto="Saldo anterior", mes=0, monto=round(saldo_anterior, 2)))
    db.add(HistorialSalon(matricula_id=m.id, salon_id=salon.id, motivo=motivo))
    if salon.nivel:
        etapa_nivel = f"nivel_{salon.nivel}"
        actual = persona.proceso.etapa if persona.proceso else "visitante"
        if ETAPAS.index(etapa_nivel) > ETAPAS.index(actual if actual in ETAPAS else "visitante"):
            _cambiar_etapa(db, persona, etapa_nivel, u, f"Matrícula en {salon.nombre}")
    return m


# ═══════════════════════════════════════════════════════════════════════════════
# AUTH
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/login")
async def login_get(request: Request):
    if get_session_user(request):
        return RedirectResponse(url="/dashboard", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"request": request, "error": None})


@app.post("/login")
async def login_post(
    request: Request,
    dni: str = Form(...),
    pin: str = Form(...),
    db: Session = Depends(get_db),
):
    dni = dni.strip()
    ip = request.client.host if request.client else "?"
    espera = login_bloqueado(dni, ip)
    if espera:
        minutos = max(1, espera // 60)
        return templates.TemplateResponse(request, "login.html", {"request": request, "dni": dni,
            "error": f"Demasiados intentos fallidos. Espera {minutos} minuto(s) e inténtalo de nuevo."})
    persona = db.query(Persona).filter(Persona.dni == dni, Persona.activo == True).first()
    if not persona or not persona.usuario or not verificar_pin(pin.strip(), persona.usuario.pin_hash):
        registrar_fallo(dni, ip)
        return templates.TemplateResponse(request, "login.html", {"request": request, "dni": dni,
            "error": "DNI o PIN incorrecto."})
    limpiar_fallos(dni)
    request.session.clear()
    login_session(request, persona, persona.usuario, db)
    if persona.usuario.debe_cambiar_pin:
        return RedirectResponse(url="/cambiar-pin", status_code=303)
    return RedirectResponse(url="/dashboard", status_code=303)


@app.post("/logout")
async def logout(request: Request):
    logout_session(request)
    return RedirectResponse(url="/login", status_code=303)


@app.get("/cambiar-pin")
async def cambiar_pin_get(request: Request):
    u = get_session_user(request)
    if not u:
        return redirect_login()
    return templates.TemplateResponse(request, "cambiar_pin.html", {"request": request, "session_user": u, "error": None})


@app.post("/cambiar-pin")
async def cambiar_pin_post(
    request: Request,
    pin_actual: str = Form(""),
    pin_nuevo: str = Form(...),
    pin_confirmar: str = Form(...),
    db: Session = Depends(get_db),
):
    u = get_session_user(request)
    if not u:
        return redirect_login()

    def _err(msg):
        return templates.TemplateResponse(request, "cambiar_pin.html",
                                          {"request": request, "session_user": u, "error": msg})

    usuario = db.query(Usuario).filter(Usuario.persona_id == u["persona_id"]).first()
    if not usuario:
        return redirect_login()
    ip = request.client.host if request.client else "?"
    if login_bloqueado(u["dni"], ip):
        return _err("Demasiados intentos fallidos. Espera unos minutos.")
    if not verificar_pin(pin_actual.strip(), usuario.pin_hash):
        registrar_fallo(u["dni"], ip)
        return _err("El PIN actual no es correcto.")
    pin_nuevo = pin_nuevo.strip()
    if pin_nuevo != pin_confirmar.strip():
        return _err("Los PIN nuevos no coinciden.")
    problema = pin_valido_nuevo(pin_nuevo, u["dni"])
    if problema:
        return _err(problema)
    usuario.pin_hash = hashear_pin(pin_nuevo)
    usuario.debe_cambiar_pin = False
    _audit(db, u, "cambiar_pin", "usuario", usuario.id)
    db.commit()
    sesion = dict(request.session["usuario"])
    sesion["debe_cambiar_pin"] = False
    request.session["usuario"] = sesion
    return _redir("/dashboard", ok="Tu PIN se cambió correctamente.")


# ═══════════════════════════════════════════════════════════════════════════════
# DASHBOARD
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/")
async def root(request: Request):
    u = get_session_user(request)
    return RedirectResponse(url="/dashboard" if u else "/login", status_code=303)


@app.get("/dashboard")
async def dashboard(request: Request, db: Session = Depends(get_db)):
    u = check_auth(request)
    if not u:
        return redirect_login()

    roles = set(u.get("roles", []))
    es_admin     = "admin" in roles
    es_tesorero  = es_admin or "tesorero" in roles
    es_maestro   = es_admin or "maestro" in roles or "encargado_devocional" in roles
    es_lider     = es_admin or "lider_g1" in roles or "lider_g2" in roles
    es_encuentro = es_admin or bool(roles & {"lider_g1", "lider_g2", "encargado_encuentro", "encargado_pre_post"})

    hoy = hoy_lima()
    primer_dia_mes = hoy.replace(day=1)

    # ── Mi caminar (todos) ───────────────────────────────────────────────────
    yo = _persona_actual(db, u)
    mi_matricula = None
    mi_saldo = None
    if yo:
        mi_matricula = (db.query(Matricula)
                        .filter(Matricula.persona_id == yo.id, Matricula.estado.in_(["activo", "por_graduarse"]))
                        .order_by(Matricula.id.desc()).first())
        mi_saldo = saldo_matricula(mi_matricula) if mi_matricula else None

    # ── Siempre: cumpleaños y próximos eventos ──────────────────────────────
    cumples_proximos = []
    for p in db.query(Persona).filter(Persona.activo == True, Persona.fecha_nacimiento != None).all():
        fn = p.fecha_nacimiento
        try:
            este_anio = fn.replace(year=hoy.year)
        except ValueError:
            este_anio = fn.replace(year=hoy.year, day=28)
        if este_anio < hoy:
            try:
                este_anio = fn.replace(year=hoy.year + 1)
            except ValueError:
                este_anio = fn.replace(year=hoy.year + 1, day=28)
        dias = (este_anio - hoy).days
        if 0 <= dias <= 7:
            cumples_proximos.append({"persona": p, "dias": dias, "fecha": este_anio})
    cumples_proximos.sort(key=lambda x: x["dias"])
    proximos_eventos = (
        db.query(Evento).filter(Evento.fecha_inicio >= hoy)
        .order_by(Evento.fecha_inicio).limit(4).all()
    )

    # ── Admin/Tesorero: finanzas ─────────────────────────────────────────────
    cobrado_mes    = None
    egresos_mes    = None
    ultimos_abonos = None
    if es_tesorero:
        cobrado_mes = sum(_ingresos_periodo(db, primer_dia_mes, hoy).values())
        egresos_mes = float(db.query(func.coalesce(func.sum(Egreso.monto), 0))
                            .filter(Egreso.fecha >= primer_dia_mes, Egreso.fecha <= hoy,
                                    Egreso.anulado.isnot(True)).scalar())
        ultimos_abonos = (db.query(Abono).filter(Abono.anulado.isnot(True))
                          .order_by(Abono.fecha.desc()).limit(5).all())

    # ── Admin/Maestro: escuela ───────────────────────────────────────────────
    total_matriculas = None
    por_graduarse    = None
    if es_maestro:
        q = db.query(Matricula)
        if not es_admin and "encargado_devocional" not in roles:
            q = q.join(Salon).filter(Salon.maestro_id == u["persona_id"])
        total_matriculas = q.filter(Matricula.estado == "activo").count()
        por_graduarse    = q.filter(Matricula.estado == "por_graduarse").count()

    # ── Admin/Lider: células (el líder ve solo su red) ───────────────────────
    total_celulas    = None
    ultimos_reportes = None
    if es_lider:
        qc = db.query(Celula).filter(Celula.activa == True)
        qr = db.query(ReporteCelula)
        if not es_admin:
            red = _red_ids(db, u["persona_id"])
            ids_celulas = [c.id for c in db.query(Celula.id).filter(Celula.lider_id.in_(red)).all()]
            qc = qc.filter(Celula.lider_id.in_(red))
            qr = qr.filter(ReporteCelula.celula_id.in_(ids_celulas or [-1]))
        total_celulas    = qc.count()
        ultimos_reportes = qr.order_by(ReporteCelula.created_at.desc()).limit(5).all()

    # ── Solo Admin: estadísticas generales y gráficos ───────────────────────
    total_personas   = None
    personas_por_mes = "{}"
    etapas_count     = "{}"
    cultos_labels    = "[]"
    cultos_asistencia = "[]"
    if es_admin:
        total_personas = db.query(Persona).filter(Persona.activo == True).count()
        seis_meses = hoy - timedelta(days=180)
        ppm: dict[str, int] = {}
        for p in db.query(Persona).filter(Persona.fecha_registro >= seis_meses).all():
            k = p.fecha_registro.strftime("%b %Y") if p.fecha_registro else None
            if k:
                ppm[k] = ppm.get(k, 0) + 1
        personas_por_mes = json.dumps(ppm)
        ec: dict[str, int] = {}
        for e in db.query(ProcesoEspiritual).all():
            ec[e.etapa] = ec.get(e.etapa, 0) + 1
        etapas_count = json.dumps(ec)
        ultimos_cultos = db.query(Culto).order_by(Culto.fecha.desc()).limit(8).all()
        conteos = dict(db.query(AsistenciaCulto.culto_id, func.count(AsistenciaCulto.id))
                       .filter(AsistenciaCulto.culto_id.in_([c.id for c in ultimos_cultos] or [-1]))
                       .group_by(AsistenciaCulto.culto_id).all())
        cultos_labels     = json.dumps([f"{c.tipo[:3].title()} {c.fecha.strftime('%d/%m')}" for c in reversed(ultimos_cultos)])
        cultos_asistencia = json.dumps([conteos.get(c.id, 0) for c in reversed(ultimos_cultos)])

    return templates.TemplateResponse(request, "dashboard.html", ctx(
        request,
        # flags de rol para el template
        es_admin=es_admin, es_tesorero=es_tesorero,
        es_maestro=es_maestro, es_lider=es_lider, es_encuentro=es_encuentro,
        yo=yo, mi_matricula=mi_matricula, mi_saldo=mi_saldo,
        egresos_mes=egresos_mes,
        # todos
        cumples_proximos=cumples_proximos,
        proximos_eventos=proximos_eventos,
        # tesorero
        cobrado_mes=cobrado_mes,
        ultimos_abonos=ultimos_abonos,
        # maestro
        total_matriculas=total_matriculas,
        por_graduarse=por_graduarse,
        # lider
        total_celulas=total_celulas,
        ultimos_reportes=ultimos_reportes,
        # admin
        total_personas=total_personas,
        personas_por_mes=personas_por_mes,
        etapas_count=etapas_count,
        cultos_labels=cultos_labels,
        cultos_asistencia=cultos_asistencia,
    ))


# ═══════════════════════════════════════════════════════════════════════════════
# PERSONAS
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/personas")
async def personas_lista(request: Request, q: str = "", rol: str = "", db: Session = Depends(get_db)):
    u, redir = require_admin(request)
    if redir:
        return redir
    query = db.query(Persona)
    if q:
        query = query.filter(
            (Persona.nombre.ilike(f"%{q}%")) |
            (Persona.apellido.ilike(f"%{q}%")) |
            (Persona.dni.ilike(f"%{q}%"))
        )
    if rol in ROLES:
        query = query.join(PersonaRol).filter(PersonaRol.rol == rol, PersonaRol.activo == True)
    personas = query.order_by(Persona.nombre).all()
    return templates.TemplateResponse(request, "personas/lista.html", ctx(
        request, personas=personas, q=q, rol_filtro=rol,
    ))


@app.get("/personas/nueva")
async def persona_nueva_get(request: Request, db: Session = Depends(get_db)):
    u, redir = require_admin(request)
    if redir:
        return redir
    return templates.TemplateResponse(request, "personas/form.html", ctx(
        request, persona=None, ETAPAS=ETAPAS, ETAPAS_DISPLAY=ETAPAS_DISPLAY, error=None,
    ))


@app.post("/personas/nueva")
async def persona_nueva_post(
    request: Request,
    dni: str = Form(...),
    nombre: str = Form(...),
    apellido: str = Form(""),
    telefono: str = Form(""),
    email: str = Form(""),
    talla_polo: str = Form(""),
    fecha_nacimiento: str = Form(""),
    roles: list[str] = Form([]),
    etapa: str = Form("visitante"),
    crear_usuario: str = Form("no"),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    dni = dni.strip()
    if db.query(Persona).filter(Persona.dni == dni).first():
        return templates.TemplateResponse(request, "personas/form.html", ctx(
            request, persona=None, ETAPAS=ETAPAS, ETAPAS_DISPLAY=ETAPAS_DISPLAY,
            error=f"Ya existe una persona con DNI {dni}.",
        ))
    from datetime import date as date_type
    fn = None
    if fecha_nacimiento:
        try:
            fn = date_type.fromisoformat(fecha_nacimiento)
        except ValueError:
            pass
    p = Persona(dni=dni, nombre=nombre.strip(), apellido=apellido.strip(),
                telefono=telefono.strip(), email=email.strip(), talla_polo=talla_polo.strip(),
                fecha_nacimiento=fn)
    db.add(p)
    db.flush()

    roles = [r for r in roles if r in ROLES]
    for rol in roles:
        db.add(PersonaRol(persona_id=p.id, rol=rol))

    db.add(ProcesoEspiritual(persona_id=p.id, etapa=etapa if etapa in ETAPAS else "visitante"))
    db.add(EtapaHistorial(persona_id=p.id, etapa=etapa if etapa in ETAPAS else "visitante",
                          motivo="Registro inicial", registrado_por_id=_uid(u)))

    if crear_usuario == "si" or roles:
        pin = pin_inicial(dni)
        db.add(Usuario(persona_id=p.id, pin_hash=hashear_pin(pin), debe_cambiar_pin=True))

    db.flush()
    _sync_lider_g12(db, p, roles)
    _audit(db, u, "crear_persona", "persona", p.id, f"{p.nombre_completo} ({dni}) roles={roles}")
    db.commit()
    return _redir(f"/personas/{p.id}", ok="Persona registrada.")


@app.get("/personas/cumpleanos")
async def cumpleanos_view(request: Request, mes: int = 0, db: Session = Depends(get_db)):
    u = check_auth(request)
    if not u:
        return redirect_login()
    hoy = hoy_lima()
    mes_actual = mes if 1 <= mes <= 12 else hoy.month
    todos = db.query(Persona).filter(Persona.activo == True, Persona.fecha_nacimiento != None).all()
    del_mes = []
    for p in todos:
        if p.fecha_nacimiento.month == mes_actual:
            try:
                cumple = p.fecha_nacimiento.replace(year=hoy.year)
            except ValueError:
                cumple = p.fecha_nacimiento.replace(year=hoy.year, day=28)
            if cumple < hoy:
                try:
                    cumple = p.fecha_nacimiento.replace(year=hoy.year + 1)
                except ValueError:
                    cumple = p.fecha_nacimiento.replace(year=hoy.year + 1, day=28)
            dias = (cumple - hoy).days
            edad = hoy.year - p.fecha_nacimiento.year
            del_mes.append({"persona": p, "dias": dias, "fecha": cumple, "edad": edad})
    del_mes.sort(key=lambda x: x["fecha"].day)
    MESES = ["Enero","Febrero","Marzo","Abril","Mayo","Junio",
             "Julio","Agosto","Septiembre","Octubre","Noviembre","Diciembre"]
    return templates.TemplateResponse(request, "personas/cumpleanos.html", ctx(
        request, del_mes=del_mes, mes_actual=mes_actual, MESES=MESES, hoy=hoy,
    ))


@app.get("/personas/{persona_id}")
async def persona_detalle(request: Request, persona_id: int, db: Session = Depends(get_db)):
    u, redir = require_admin(request)
    if redir:
        return redir
    p = db.query(Persona).filter(Persona.id == persona_id).first()
    if not p:
        return RedirectResponse(url="/personas", status_code=303)
    # Trazabilidad
    asistencias = (
        db.query(AsistenciaLider)
        .filter(AsistenciaLider.persona_id == p.id)
        .order_by(AsistenciaLider.id.desc()).limit(20).all()
    )
    reportes_lider = (
        db.query(ReporteCelula)
        .filter(ReporteCelula.lider_dni == p.dni)
        .order_by(ReporteCelula.fecha.desc()).limit(20).all()
    ) if p.dni else []
    inscripciones_encuentro = (
        db.query(InscripcionEncuentro)
        .filter(InscripcionEncuentro.persona_id == p.id)
        .order_by(InscripcionEncuentro.fecha_inscripcion.desc()).all()
    )
    return templates.TemplateResponse(request, "personas/detalle.html", ctx(
        request, p=p, ETAPAS=ETAPAS, ETAPAS_DISPLAY=ETAPAS_DISPLAY,
        ROLES=ROLES, saldo_fn=saldo_matricula,
        asistencias=asistencias,
        reportes_lider=reportes_lider,
        inscripciones_encuentro=inscripciones_encuentro,
        **_datos_ficha(db, p),
    ))


def _datos_ficha(db: Session, p: Persona) -> dict:
    lideres = (db.query(Persona).join(LiderG12, LiderG12.persona_id == Persona.id)
               .filter(LiderG12.activo == True, Persona.id != p.id).order_by(Persona.nombre).all())
    staff = (db.query(Persona).join(PersonaRol)
             .filter(PersonaRol.activo == True, PersonaRol.rol != "miembro", Persona.activo == True,
                     Persona.id != p.id)
             .distinct().order_by(Persona.nombre).all())
    return {
        "celulas": db.query(Celula).filter(Celula.activa == True).order_by(Celula.nombre_casa).all(),
        "g12": db.query(LiderG12).filter(LiderG12.persona_id == p.id).first(),
        "lideres_g12": lideres,
        "consolidadores": staff,
        "historial_etapas": (db.query(EtapaHistorial).filter(EtapaHistorial.persona_id == p.id)
                             .order_by(EtapaHistorial.fecha.desc()).limit(20).all()),
        "seguimientos": (db.query(Seguimiento).filter(Seguimiento.persona_id == p.id)
                         .order_by(Seguimiento.fecha.desc(), Seguimiento.id.desc()).limit(20).all()),
        "hoy": hoy_lima().isoformat(),
    }


@app.post("/personas/{persona_id}/editar")
async def persona_editar(
    request: Request, persona_id: int,
    dni: str = Form(""),
    nombre: str = Form(...), apellido: str = Form(""),
    telefono: str = Form(""), email: str = Form(""),
    talla_polo: str = Form(""),
    fecha_nacimiento: str = Form(""),
    direccion: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    p = db.query(Persona).filter(Persona.id == persona_id).first()
    if not p:
        return RedirectResponse(url="/personas", status_code=303)
    error = None
    dni = dni.strip()
    if dni and dni != p.dni:
        conflicto = db.query(Persona).filter(Persona.dni == dni, Persona.id != persona_id).first()
        if conflicto:
            error = f"El DNI {dni} ya está registrado para {conflicto.nombre_completo}."
        else:
            p.dni = dni
    if not error:
        p.nombre = nombre.strip(); p.apellido = apellido.strip()
        p.telefono = telefono.strip(); p.email = email.strip()
        p.talla_polo = talla_polo.strip()
        p.direccion = direccion.strip()[:200]
        if fecha_nacimiento:
            fn = _fecha(fecha_nacimiento)
            if fn:
                p.fecha_nacimiento = fn
        _audit(db, u, "editar_persona", "persona", p.id, f"dni={p.dni}")
        db.commit()
        return _redir(f"/personas/{persona_id}", ok="Datos actualizados.")
    return templates.TemplateResponse(request, "personas/detalle.html", ctx(
        request, p=p, ETAPAS=ETAPAS, ETAPAS_DISPLAY=ETAPAS_DISPLAY,
        ROLES=ROLES, saldo_fn=saldo_matricula, error=error,
        asistencias=[], reportes_lider=[], inscripciones_encuentro=[],
        **_datos_ficha(db, p),
    ))


@app.post("/personas/{persona_id}/roles")
async def persona_roles(
    request: Request, persona_id: int,
    roles: list[str] = Form([]),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    p = db.query(Persona).filter(Persona.id == persona_id).first()
    if not p:
        return RedirectResponse(url="/personas", status_code=303)

    roles = [r for r in roles if r in ROLES]
    if p.id == u["persona_id"] and "admin" not in roles:
        return _redir(f"/personas/{persona_id}", error="No puedes quitarte a ti mismo el rol de administrador.")
    antes = p.lista_roles()
    # Marcar todos inactivos, luego activar los seleccionados
    for pr in p.roles:
        pr.activo = False
    for rol in roles:
        existing = next((r for r in p.roles if r.rol == rol), None)
        if existing:
            existing.activo = True
        else:
            db.add(PersonaRol(persona_id=p.id, rol=rol))

    # Crear usuario si no tiene y tiene roles
    if roles and not p.usuario:
        db.add(Usuario(persona_id=p.id, pin_hash=hashear_pin(pin_inicial(p.dni)), debe_cambiar_pin=True))

    _sync_lider_g12(db, p, roles)
    _audit(db, u, "cambiar_roles", "persona", p.id, f"{antes} -> {roles}")
    db.commit()
    return _redir(f"/personas/{persona_id}", ok="Roles actualizados.")


@app.post("/personas/{persona_id}/g12")
async def persona_g12(
    request: Request, persona_id: int,
    supervisor_id: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    reg = db.query(LiderG12).filter(LiderG12.persona_id == persona_id).first()
    if not reg:
        return _redir(f"/personas/{persona_id}", error="Primero asigna el rol Líder G12 (1ª o 2ª gen.).")
    sup = int(supervisor_id) if supervisor_id.isdigit() else None
    if sup and sup in _red_ids(db, persona_id):
        return _redir(f"/personas/{persona_id}", error="Ese supervisor crearía un ciclo en la red.")
    reg.supervisor_id = sup
    _audit(db, u, "cambiar_supervisor_g12", "persona", persona_id, f"supervisor={sup}")
    db.commit()
    return _redir(f"/personas/{persona_id}", ok="Supervisor G12 actualizado.")


@app.post("/personas/{persona_id}/consolidador")
async def persona_consolidador(
    request: Request, persona_id: int,
    consolidador_id: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "lider_g1", "lider_g2", "encargado_pre_post")
    if redir:
        return redir
    p = db.get(Persona, persona_id)
    if p:
        p.consolidador_id = int(consolidador_id) if consolidador_id.isdigit() else None
        _audit(db, u, "asignar_consolidador", "persona", p.id, f"consolidador={p.consolidador_id}")
        db.commit()
    destino = "/consolidacion" if not _es_admin(u) else f"/personas/{persona_id}"
    return _redir(destino, ok="Consolidador asignado.")


@app.post("/personas/{persona_id}/celula")
async def persona_celula(
    request: Request, persona_id: int,
    celula_id: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    p = db.query(Persona).filter(Persona.id == persona_id).first()
    if not p:
        return RedirectResponse(url="/personas", status_code=303)
    p.celula_id = int(celula_id) if celula_id.isdigit() else None
    db.commit()
    return _redir(f"/personas/{persona_id}", ok="Célula actualizada.")


@app.post("/personas/{persona_id}/etapa")
async def persona_etapa(
    request: Request, persona_id: int,
    etapa: str = Form(...),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    p = db.query(Persona).filter(Persona.id == persona_id).first()
    if not p or etapa not in ETAPAS:
        return _redir(f"/personas/{persona_id}", error="Etapa no válida.")
    _cambiar_etapa(db, p, etapa, u, "Cambio manual")
    db.commit()
    return _redir(f"/personas/{persona_id}", ok="Etapa actualizada.")


@app.post("/personas/{persona_id}/reset-pin")
async def persona_reset_pin(
    request: Request, persona_id: int,
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    p = db.query(Persona).filter(Persona.id == persona_id).first()
    if p:
        if p.usuario:
            p.usuario.pin_hash = hashear_pin(pin_inicial(p.dni))
            p.usuario.debe_cambiar_pin = True
        else:
            db.add(Usuario(persona_id=p.id, pin_hash=hashear_pin(pin_inicial(p.dni)), debe_cambiar_pin=True))
        limpiar_fallos(p.dni)
        _audit(db, u, "reset_pin", "persona", p.id)
        db.commit()
    return _redir(f"/personas/{persona_id}",
                  ok="PIN restablecido a los primeros 4 números del DNI. Deberá cambiarlo al ingresar.")


@app.post("/personas/{persona_id}/toggle")
async def persona_toggle(request: Request, persona_id: int, db: Session = Depends(get_db)):
    u, redir = require_admin(request)
    if redir:
        return redir
    p = db.query(Persona).filter(Persona.id == persona_id).first()
    if p and p.id == u["persona_id"]:
        return _redir(f"/personas/{persona_id}", error="No puedes desactivar tu propia cuenta.")
    if p:
        p.activo = not p.activo
        _audit(db, u, "activar_persona" if p.activo else "desactivar_persona", "persona", p.id)
        db.commit()
    return _redir(f"/personas/{persona_id}", ok="Estado actualizado.")


# ═══════════════════════════════════════════════════════════════════════════════
# ESCUELA
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/escuela")
async def escuela(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "maestro", "encargado_devocional")
    if redir:
        return redir
    q = db.query(Salon)
    if not _es_admin(u) and "encargado_devocional" not in u["roles"]:
        q = q.filter(Salon.maestro_id == u["persona_id"])
    salones = q.order_by(Salon.activo.desc(), Salon.nivel).all()
    maestros = db.query(Persona).join(PersonaRol).filter(
        PersonaRol.rol == "maestro", PersonaRol.activo == True, Persona.activo == True,
    ).order_by(Persona.nombre).all()
    return templates.TemplateResponse(request, "escuela/salones.html", ctx(
        request, salones=salones, maestros=maestros, anio_actual=hoy_lima().year,
    ))


@app.post("/escuela/salones")
async def salon_crear(
    request: Request,
    nivel: int = Form(...), nombre: str = Form(""),
    turno: str = Form(""), anio: str = Form(""),
    maestro_id: str = Form(""), fecha_inicio: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    if not 1 <= nivel <= 6:
        return _redir("/escuela", error="El nivel debe estar entre 1 y 6.")
    s = Salon(
        nivel=nivel, nombre=nombre.strip() or f"Nivel {nivel}",
        turno=turno.strip(),
        anio=int(anio) if anio.strip().isdigit() else hoy_lima().year,
        maestro_id=int(maestro_id) if maestro_id.isdigit() else None,
        fecha_inicio=fecha_inicio,
    )
    db.add(s); db.flush()
    _audit(db, u, "crear_salon", "salon", s.id, s.nombre)
    db.commit()
    return _redir(f"/escuela/salones/{s.id}", ok="Salón creado.")


@app.post("/escuela/salones/{salon_id}/editar")
async def salon_editar(
    request: Request, salon_id: int,
    nombre: str = Form(...), nivel: int = Form(...), turno: str = Form(""),
    anio: str = Form(""), maestro_id: str = Form(""), activo: str = Form("1"),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    s = db.get(Salon, salon_id)
    if not s:
        return _redir("/escuela", error="Salón no encontrado.")
    s.nombre = nombre.strip() or s.nombre
    if 1 <= nivel <= 6:
        s.nivel = nivel
    s.turno = turno.strip()
    if anio.strip().isdigit():
        s.anio = int(anio)
    s.maestro_id = int(maestro_id) if maestro_id.isdigit() else None
    s.activo = activo == "1"
    _audit(db, u, "editar_salon", "salon", s.id, f"maestro={s.maestro_id} activo={s.activo}")
    db.commit()
    return _redir(f"/escuela/salones/{salon_id}", ok="Salón actualizado.")


@app.get("/escuela/salones/{salon_id}")
async def salon_detalle(request: Request, salon_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "maestro", "encargado_devocional")
    if redir:
        return redir
    salon = db.get(Salon, salon_id)
    if not _puede_salon(u, salon, devocional=True):
        return _redir("/escuela", error="Ese salón no está asignado a ti.")
    maestros = db.query(Persona).join(PersonaRol).filter(
        PersonaRol.rol == "maestro", PersonaRol.activo == True, Persona.activo == True,
    ).order_by(Persona.nombre).all() if _es_admin(u) else []
    return templates.TemplateResponse(request, "escuela/salon_detalle.html", ctx(
        request, salon=salon, saldo_fn=saldo_matricula, maestros=maestros,
    ))


@app.post("/escuela/salones/{salon_id}/matricular")
async def matricular(
    request: Request, salon_id: int,
    dni: str = Form(...), saldo_anterior: str = Form("0"),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    salon = db.get(Salon, salon_id)
    if not _puede_salon(u, salon):
        return _redir("/escuela", error="Ese salón no está asignado a ti.")
    dni = dni.strip()
    persona = db.query(Persona).filter(Persona.dni == dni).first()
    if not persona:
        return _redir(f"/escuela/salones/{salon_id}",
                      error=f"No existe ninguna persona con DNI {dni}. Pide al administrador que la registre.")
    activa = db.query(Matricula).filter(
        Matricula.persona_id == persona.id, Matricula.estado.in_(["activo", "por_graduarse"]),
    ).first()
    if activa:
        donde = activa.salon.nombre if activa.salon else "otro salón"
        return _redir(f"/escuela/salones/{salon_id}",
                      error=f"{persona.nombre_completo} ya tiene una matrícula activa en {donde}.")
    saldo = _monto(saldo_anterior) or 0.0
    m = _crear_matricula(db, persona, salon, u, saldo_anterior=saldo)
    pend = db.query(PendienteMatricula).filter(PendienteMatricula.persona_id == persona.id,
                                                PendienteMatricula.estado == "pendiente").all()
    for pm in pend:
        pm.estado = "matriculado"
    _audit(db, u, "matricular", "matricula", m.id, f"{persona.dni} -> {salon.nombre}")
    db.commit()
    return _redir(f"/escuela/salones/{salon_id}", ok=f"{persona.nombre_completo} matriculado.")


@app.get("/escuela/matriculas/{matricula_id}")
async def matricula_detalle(request: Request, matricula_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    m = _matricula_permitida(db, u, matricula_id)
    if not m:
        return _redir("/escuela", error="Esa matrícula no pertenece a tus salones.")
    q_salones = db.query(Salon).filter(Salon.activo == True)
    if not _es_admin(u):
        q_salones = q_salones.filter(Salon.maestro_id == u["persona_id"])
    return templates.TemplateResponse(request, "escuela/matricula_detalle.html", ctx(
        request, m=m, saldo=saldo_matricula(m), salones=q_salones.order_by(Salon.nivel).all(),
        ESTADOS=ESTADOS_MATRICULA, componentes=componentes_nota(m),
        nota_oficial=calcular_nota_oficial(m),
    ))


@app.post("/escuela/matriculas/{matricula_id}/abono")
async def matricula_abono(
    request: Request, matricula_id: int,
    monto: str = Form(...), metodo: str = Form("efectivo"), notas: str = Form(""),
    fecha: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "maestro", "tesorero")
    if redir:
        return redir
    m = db.get(Matricula, matricula_id)
    if not m or not ("tesorero" in u["roles"] or _puede_salon(u, m.salon)):
        return _redir("/escuela", error="Esa matrícula no pertenece a tus salones.")
    valor = _monto(monto)
    if valor is None:
        return _redir(f"/escuela/matriculas/{matricula_id}", error="Ingresa un monto válido mayor a 0.")
    f = _fecha(fecha, hoy_lima())
    a = Abono(matricula_id=matricula_id, monto=valor, metodo=metodo[:20], notas=notas.strip()[:200],
              fecha=datetime.combine(f, ahora_lima().time()), registrado_por_id=_uid(u))
    db.add(a); db.flush()
    _audit(db, u, "registrar_abono", "abono", a.id, f"matricula={matricula_id} monto={valor}")
    db.commit()
    return _redir(f"/escuela/matriculas/{matricula_id}", ok=f"Pago de S/. {valor:.2f} registrado.")


@app.post("/escuela/abonos/{abono_id}/anular")
async def abono_anular(request: Request, abono_id: int, motivo: str = Form(""),
                       db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    a = db.get(Abono, abono_id)
    if not a:
        return _redir("/escuela", error="Pago no encontrado.")
    if not motivo.strip():
        return _redir(f"/escuela/matriculas/{a.matricula_id}", error="Indica el motivo de la anulación.")
    a.anulado = True
    a.anulado_por_id = _uid(u)
    a.anulado_motivo = motivo.strip()[:200]
    a.anulado_en = ahora_lima()
    _audit(db, u, "anular_abono", "abono", a.id, f"monto={a.monto} motivo={a.anulado_motivo}")
    db.commit()
    return _redir(f"/escuela/matriculas/{a.matricula_id}", ok="Pago anulado. Queda registrado en el historial.")


@app.post("/escuela/matriculas/{matricula_id}/nota")
async def matricula_nota(
    request: Request, matricula_id: int,
    trabajo_final: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    m = _matricula_permitida(db, u, matricula_id)
    if not m:
        return _redir("/escuela", error="Esa matrícula no pertenece a tus salones.")
    if not m.nota:
        m.nota = Nota(matricula_id=matricula_id)
        db.add(m.nota); db.flush()
    if trabajo_final.strip() and _nota(trabajo_final) is None:
        return _redir(f"/escuela/matriculas/{matricula_id}", error="La nota debe estar entre 0 y 20.")
    m.nota.trabajo_final = _nota(trabajo_final)
    _sync_nota_final(db, m)
    db.commit()
    return _redir(f"/escuela/matriculas/{matricula_id}", ok="Nota guardada.")


@app.post("/escuela/matriculas/{matricula_id}/estado")
async def matricula_estado(
    request: Request, matricula_id: int,
    estado: str = Form(...), db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    m = _matricula_permitida(db, u, matricula_id)
    if not m:
        return _redir("/escuela", error="Esa matrícula no pertenece a tus salones.")
    if estado not in ESTADOS_MATRICULA:
        return _redir(f"/escuela/matriculas/{matricula_id}", error="Estado no válido.")
    anterior = m.estado
    m.estado = estado
    aviso = "Estado actualizado."
    if estado == "graduado" and anterior != "graduado" and m.persona and m.salon:
        nivel = m.salon.nivel or 0
        if nivel >= 6:
            _cambiar_etapa(db, m.persona, "graduado", u, f"Graduado de {m.salon.nombre}")
            aviso = "¡Graduado de la Escuela de Liderazgo!"
        elif nivel >= 1:
            _cambiar_etapa(db, m.persona, f"nivel_{nivel + 1}", u, f"Aprobó {m.salon.nombre}")
            ya = db.query(PendienteMatricula).filter(PendienteMatricula.persona_id == m.persona_id,
                                                      PendienteMatricula.estado == "pendiente").first()
            if not ya:
                db.add(PendienteMatricula(persona_id=m.persona_id, nivel_sugerido=f"Nivel {nivel + 1}",
                                          notas=f"Aprobó {m.salon.nombre}"))
            aviso = f"Graduado. Quedó en la lista de pendientes para el Nivel {nivel + 1}."
        _sync_nota_final(db, m)
    _audit(db, u, "estado_matricula", "matricula", m.id, f"{anterior} -> {estado}")
    db.commit()
    return _redir(f"/escuela/matriculas/{matricula_id}", ok=aviso)


@app.get("/escuela/matriculas/{matricula_id}/certificado")
async def matricula_certificado(request: Request, matricula_id: int, db: Session = Depends(get_db)):
    u = check_auth(request)
    if not u:
        return redirect_login()
    m = db.get(Matricula, matricula_id)
    propio = m and m.persona_id == u["persona_id"]
    if not m or not (propio or _puede_salon(u, m.salon)) or m.estado != "graduado":
        return _redir("/dashboard", error="El certificado está disponible solo para matrículas graduadas.")
    return templates.TemplateResponse(request, "escuela/certificado.html", ctx(
        request, m=m, nota=calcular_nota_oficial(m), hoy=hoy_lima(),
    ))


@app.post("/escuela/matriculas/{matricula_id}/cambiar-salon")
async def matricula_cambiar_salon(
    request: Request, matricula_id: int,
    nuevo_salon_id: int = Form(...), motivo: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_admin(request)
    if redir:
        return redir
    m = db.get(Matricula, matricula_id)
    nuevo = db.get(Salon, nuevo_salon_id)
    if not m or not nuevo:
        return _redir("/escuela", error="Matrícula o salón no encontrado.")
    hist_actual = db.query(HistorialSalon).filter(
        HistorialSalon.matricula_id == matricula_id,
        HistorialSalon.fecha_salida == None,
    ).first()
    if hist_actual:
        hist_actual.fecha_salida = ahora_lima()
    m.salon_id = nuevo_salon_id
    db.add(HistorialSalon(matricula_id=m.id, salon_id=nuevo_salon_id, motivo=motivo.strip()))
    _audit(db, u, "cambiar_salon", "matricula", m.id, f"-> {nuevo.nombre}")
    db.commit()
    return _redir(f"/escuela/matriculas/{matricula_id}", ok=f"Movido a {nuevo.nombre}.")


# Vista estudiante: ver sus propias notas
@app.get("/mis-notas")
async def mis_notas(request: Request, db: Session = Depends(get_db)):
    u = check_auth(request)
    if not u:
        return redirect_login()
    persona = _persona_actual(db, u)
    if not persona:
        return templates.TemplateResponse(request, "escuela/mis_notas.html", ctx(
            request, matriculas=[], saldo_fn=None,
            error="No se encontró tu perfil. Contacta al administrador.",
        ))
    matriculas = db.query(Matricula).filter(Matricula.persona_id == persona.id).order_by(Matricula.id.desc()).all()
    return templates.TemplateResponse(request, "escuela/mis_notas.html", ctx(
        request, matriculas=matriculas, saldo_fn=saldo_matricula, nota_fn=calcular_nota_oficial,
    ))


@app.get("/mi-perfil")
async def mi_perfil(request: Request, db: Session = Depends(get_db)):
    u = check_auth(request)
    if not u:
        return redirect_login()
    yo = _persona_actual(db, u)
    if not yo:
        return redirect_login()
    diezmos = (db.query(Diezmo).filter(Diezmo.persona_id == yo.id, Diezmo.anulado.isnot(True))
               .order_by(Diezmo.fecha.desc()).limit(24).all())
    inscripciones = (db.query(InscripcionEncuentro).filter(InscripcionEncuentro.persona_id == yo.id)
                     .order_by(InscripcionEncuentro.fecha_inscripcion.desc()).all())
    grupos_abiertos = (db.query(GrupoEncuentro).filter(GrupoEncuentro.estado == "activo")
                       .order_by(GrupoEncuentro.fecha_encuentro).all())
    historial = (db.query(EtapaHistorial).filter(EtapaHistorial.persona_id == yo.id)
                 .order_by(EtapaHistorial.fecha.desc()).limit(10).all())
    return templates.TemplateResponse(request, "mi_perfil.html", ctx(
        request, yo=yo, diezmos=diezmos, inscripciones=inscripciones,
        grupos_abiertos=grupos_abiertos, historial=historial,
        matriculas=sorted(yo.matriculas, key=lambda m: m.id, reverse=True),
        saldo_fn=saldo_matricula,
    ))


@app.post("/mi-perfil")
async def mi_perfil_post(
    request: Request,
    telefono: str = Form(""), email: str = Form(""),
    direccion: str = Form(""), talla_polo: str = Form(""),
    fecha_nacimiento: str = Form(""),
    db: Session = Depends(get_db),
):
    u = check_auth(request)
    if not u:
        return redirect_login()
    yo = _persona_actual(db, u)
    yo.telefono = telefono.strip()[:20]
    yo.email = email.strip()[:120]
    yo.direccion = direccion.strip()[:200]
    if talla_polo in ("", "XS", "S", "M", "L", "XL", "XXL"):
        yo.talla_polo = talla_polo
    fn = _fecha(fecha_nacimiento)
    if fn:
        yo.fecha_nacimiento = fn
    db.commit()
    return _redir("/mi-perfil", ok="Tus datos se guardaron.")


@app.post("/mi-perfil/pedido")
async def mi_perfil_pedido(request: Request, tipo: str = Form("oracion"), detalle: str = Form(""),
                           db: Session = Depends(get_db)):
    """Pedido de oración o de inscripción al Encuentro: queda como seguimiento para su consolidador/líder."""
    u = check_auth(request)
    if not u:
        return redirect_login()
    yo = _persona_actual(db, u)
    if tipo not in ("oracion", "encuentro"):
        tipo = "oracion"
    texto = detalle.strip()[:500]
    if tipo == "oracion" and not texto:
        return _redir("/mi-perfil", error="Escribe tu pedido de oración.")
    db.add(Seguimiento(
        persona_id=yo.id, consolidador_id=yo.consolidador_id, fecha=hoy_lima(),
        tipo="oracion" if tipo == "oracion" else "mensaje",
        resultado="pendiente",
        notas=("🙏 Pedido de oración: " + texto) if tipo == "oracion" else ("🕊️ Quiere inscribirse al Encuentro. " + texto),
    ))
    db.commit()
    return _redir("/mi-perfil", ok="Tu pedido fue enviado a tu líder. ¡Dios te bendiga!")


# ═══════════════════════════════════════════════════════════════════════════════
# CÉLULAS
# ═══════════════════════════════════════════════════════════════════════════════

def _celulas_visibles(db: Session, u: dict, incluir_inactivas: bool = False) -> list[Celula]:
    """Admin ve todas; un líder ve las células de su red G12; cualquier otro, las que lidera."""
    q = db.query(Celula)
    if not incluir_inactivas:
        q = q.filter(Celula.activa == True)
    if not _es_admin(u):
        if {"lider_g1", "lider_g2"} & set(u.get("roles", [])):
            ids = _red_ids(db, u["persona_id"])
        else:
            ids = {u["persona_id"]}
        q = q.filter(Celula.lider_id.in_(ids))
    return q.order_by(Celula.nombre_casa).all()


def _lideres_asignables(db: Session, u: dict) -> list[Persona]:
    q = db.query(Persona).filter(Persona.activo == True)
    if not _es_admin(u):
        q = q.filter(Persona.id.in_(_red_ids(db, u["persona_id"])))
    return q.order_by(Persona.nombre, Persona.apellido).all()


@app.get("/celulas")
async def celulas_lista(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    celulas = _celulas_visibles(db, u, incluir_inactivas=True)
    ids = [c.id for c in celulas]
    q = db.query(ReporteCelula)
    if not _es_admin(u):
        q = q.filter(ReporteCelula.celula_id.in_(ids or [-1]))
    reportes = q.order_by(ReporteCelula.fecha.desc().nullslast(), ReporteCelula.created_at.desc()).limit(80).all()
    return templates.TemplateResponse(request, "celulas/lista.html", ctx(
        request, reportes=reportes, celulas=celulas,
        lideres=_lideres_asignables(db, u),
    ))


@app.post("/celulas/nueva")
async def celula_crear(
    request: Request,
    nombre_casa: str = Form(...), emoji: str = Form("🏠"), lider_id: int = Form(0),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    nombre = nombre_casa.strip()[:60]
    if not nombre:
        return _redir("/celulas", error="Ponle un nombre a la célula.")
    permitidos = {p.id for p in _lideres_asignables(db, u)}
    if lider_id and lider_id not in permitidos:
        return _redir("/celulas", error="Solo puedes asignar líderes de tu red.")
    c = Celula(nombre_casa=nombre, emoji=(emoji.strip() or "🏠")[:10], lider_id=lider_id or None, activa=True)
    db.add(c); db.flush()
    _audit(db, u, "crear", "celula", c.id, nombre)
    db.commit()
    return _redir("/celulas", ok=f"Célula «{nombre}» creada.")


@app.post("/celulas/{celula_id}/editar")
async def celula_editar(
    request: Request, celula_id: int,
    nombre_casa: str = Form(...), emoji: str = Form("🏠"), lider_id: int = Form(0),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    c = db.get(Celula, celula_id)
    if not c or c not in _celulas_visibles(db, u, incluir_inactivas=True):
        return _redir("/celulas", error="No tienes acceso a esa célula.")
    permitidos = {p.id for p in _lideres_asignables(db, u)}
    if lider_id and lider_id not in permitidos:
        return _redir("/celulas", error="Solo puedes asignar líderes de tu red.")
    c.nombre_casa = nombre_casa.strip()[:60] or c.nombre_casa
    c.emoji = (emoji.strip() or "🏠")[:10]
    c.lider_id = lider_id or None
    _audit(db, u, "editar", "celula", c.id, c.nombre_casa)
    db.commit()
    return _redir("/celulas", ok="Célula actualizada.")


@app.post("/celulas/{celula_id}/toggle")
async def celula_toggle(request: Request, celula_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    c = db.get(Celula, celula_id)
    if not c or c not in _celulas_visibles(db, u, incluir_inactivas=True):
        return _redir("/celulas", error="No tienes acceso a esa célula.")
    c.activa = not c.activa
    _audit(db, u, "activar" if c.activa else "desactivar", "celula", c.id, c.nombre_casa)
    db.commit()
    return _redir("/celulas", ok="Célula " + ("activada." if c.activa else "desactivada."))


@app.get("/celulas/formulario")
async def celula_formulario(request: Request, db: Session = Depends(get_db)):
    u = request.session.get("usuario")
    if not u:
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(request, "celulas/formulario.html", {
        "request": request, "celulas": _celulas_visibles(db, u),
    })


@app.post("/api/celulas/reporte")
async def celula_reporte_api(request: Request, db: Session = Depends(get_db)):
    u = request.session.get("usuario")
    if not u:
        return JSONResponse({"ok": False, "error": "Inicia sesión para enviar el reporte."}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Datos inválidos."}, status_code=400)

    visibles = {c.id: c for c in _celulas_visibles(db, u)}
    lider_dni = str(data.get("lider_dni", "")).strip()
    lider_obj = db.query(Persona).filter(Persona.dni == lider_dni).first() if lider_dni else None

    celula = None
    try:
        cid = int(data.get("celula_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    if cid:
        celula = visibles.get(cid)
    elif lider_obj:
        celula = next((c for c in visibles.values() if c.lider_id == lider_obj.id), None)
    if not celula:
        return JSONResponse({"ok": False, "error": "No encontramos una célula tuya (o de tu red) para este líder. "
                                                   "Pide que la creen en el menú Células."}, status_code=400)
    if not lider_obj:
        lider_obj = celula.lider

    fecha_obj = _fecha(str(data.get("fecha_reunion", "") or data.get("fecha", "")), hoy_lima())
    if fecha_obj > hoy_lima():
        return JSONResponse({"ok": False, "error": "La fecha de la reunión no puede ser futura."}, status_code=400)

    asistentes_data = data.get("asistentes") or []
    if not isinstance(asistentes_data, list) or len(asistentes_data) > 200:
        return JSONResponse({"ok": False, "error": "Lista de asistentes inválida."}, status_code=400)
    es_nueva = data.get("es_nueva_celula", False)
    if isinstance(es_nueva, str):
        es_nueva = es_nueva.lower() in ("si", "sí", "true", "1")

    ofrenda = _monto0(data.get("ofrenda") or 0)
    if ofrenda is None:
        return JSONResponse({"ok": False, "error": "El monto de la ofrenda no es válido."}, status_code=400)

    total_nuevos = sum(1 for a in asistentes_data if isinstance(a, dict) and (a.get("tipo") == "nuevo" or a.get("nuevo")))

    reporte = ReporteCelula(
        celula_id=celula.id,
        lider_dni=lider_obj.dni if lider_obj else lider_dni,
        lider_nombre=lider_obj.nombre_completo if lider_obj else "",
        tema=str(data.get("tema", ""))[:200],
        fecha=fecha_obj,
        hora=str(data.get("hora_inicio", "") or data.get("hora", ""))[:10],
        direccion=str(data.get("direccion", "") or data.get("dir", ""))[:200],
        tipo=str(data.get("tipo_celula", "") or data.get("celula", "abierta"))[:20],
        modalidad=str(data.get("modalidad", "presencial"))[:20],
        es_nueva=bool(es_nueva),
        ofrenda=ofrenda,
        observaciones=str(data.get("observaciones", "") or data.get("obs", ""))[:2000],
        total_asistentes=len(asistentes_data),
        total_nuevos=total_nuevos,
    )
    db.add(reporte); db.flush()

    for a in asistentes_data:
        if not isinstance(a, dict):
            continue
        nombre_a = str(a.get("nombre", "")).strip()[:150]
        if not nombre_a:
            continue
        es_nuevo = a.get("tipo") == "nuevo" or bool(a.get("nuevo"))
        dni_a = str(a.get("dni", "")).strip()
        persona_a = None
        if dni_a.isdigit() and 8 <= len(dni_a) <= 12:
            persona_a = db.query(Persona).filter(Persona.dni == dni_a).first()
            if not persona_a:
                persona_a = Persona(dni=dni_a, nombre=nombre_a, apellido="", celula_id=celula.id,
                                    telefono=str(a.get("telefono", "") or a.get("celular", ""))[:20],
                                    consolidador_id=celula.lider_id)
                db.add(persona_a); db.flush()
                db.add(ProcesoEspiritual(persona_id=persona_a.id, etapa="visitante"))
                db.add(EtapaHistorial(persona_id=persona_a.id, etapa="visitante",
                                      motivo=f"Llegó por la célula {celula.nombre_casa}",
                                      registrado_por_id=_uid(u)))
            elif not persona_a.celula_id:
                persona_a.celula_id = celula.id

        db.add(AsistenteCelula(
            reporte_id=reporte.id,
            persona_id=persona_a.id if persona_a else None,
            nombre=nombre_a,
            es_nuevo=es_nuevo,
            celular=str(a.get("telefono", "") or a.get("celular", ""))[:20],
            direccion=str(a.get("como_llego", "") or a.get("direccion", ""))[:200],
        ))
    _audit(db, u, "crear", "reporte_celula", reporte.id, f"{celula.nombre_casa} {fecha_obj}")
    db.commit()
    return JSONResponse({"ok": True, "reporte_id": reporte.id})


# ═══════════════════════════════════════════════════════════════════════════════
# LIDERAZGO — CHECKIN REUNIÓN DE LÍDERES
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/liderazgo/reuniones")
async def reuniones_lista(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    reuniones = db.query(ReunionLideres).order_by(ReunionLideres.fecha.desc()).limit(20).all()
    return templates.TemplateResponse(request, "liderazgo/reuniones.html", ctx(
        request, reuniones=reuniones,
    ))


@app.post("/liderazgo/reuniones")
async def reunion_crear(
    request: Request,
    descripcion: str = Form("Reunión de líderes"),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    persona = _persona_actual(db, u)
    r = ReunionLideres(
        fecha=hoy_lima(),
        descripcion=descripcion.strip(),
        creada_por_id=persona.id if persona else None,
    )
    db.add(r); db.commit()
    return RedirectResponse(url=f"/liderazgo/checkin/{r.id}", status_code=303)


@app.get("/liderazgo/checkin/{reunion_id}")
async def checkin_get(request: Request, reunion_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    reunion = db.get(ReunionLideres, reunion_id)
    if not reunion:
        return RedirectResponse(url="/liderazgo/reuniones", status_code=303)
    return templates.TemplateResponse(request, "liderazgo/checkin.html", {
        "request": request, "reunion": reunion,
    })


@app.post("/liderazgo/checkin/{reunion_id}")
async def checkin_post(request: Request, reunion_id: int, db: Session = Depends(get_db)):
    u = request.session.get("usuario")
    roles = set(u.get("roles", [])) if u else set()
    if not u or not ({"admin", "lider_g1", "lider_g2"} & roles):
        return JSONResponse({"ok": False, "error": "Sin permiso. Inicia sesión como líder."}, status_code=403)
    reunion = db.get(ReunionLideres, reunion_id)
    if not reunion:
        return JSONResponse({"ok": False, "error": "Reunión no encontrada."})
    # El JS envía JSON; se aceptan también formularios clásicos.
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            dni = str((await request.json()).get("dni", ""))
        except Exception:
            dni = ""
    else:
        dni = str((await request.form()).get("dni", ""))
    dni = dni.strip()
    if not dni:
        return JSONResponse({"ok": False, "error": "Ingresa un DNI."})

    persona = db.query(Persona).filter(Persona.dni == dni, Persona.activo == True).first()
    if not persona:
        return JSONResponse({"ok": False, "no_encontrado": True, "error": f"DNI {dni} no está registrado en el sistema."})

    ya = db.query(AsistenciaLider).filter(
        AsistenciaLider.reunion_id == reunion_id,
        AsistenciaLider.persona_id == persona.id,
    ).first()
    if ya:
        return JSONResponse({"ok": True, "ya_registrado": True, "nombre": persona.nombre_completo})

    hora = ahora_lima().strftime("%H:%M")
    db.add(AsistenciaLider(reunion_id=reunion_id, persona_id=persona.id, hora_entrada=hora))
    db.commit()
    return JSONResponse({"ok": True, "ya_registrado": False, "nombre": persona.nombre_completo, "hora": hora})


# ═══════════════════════════════════════════════════════════════════════════════
# OFRENDAS
# ═══════════════════════════════════════════════════════════════════════════════

TIPOS_CULTO = ("miercoles", "sabado", "domingo", "especial")
CONCEPTOS_OFRENDA = ("ofrenda", "siembra_mision", "primicia", "pacto")


@app.get("/ofrendas")
async def ofrendas(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    cultos = db.query(Culto).order_by(Culto.fecha.desc()).limit(30).all()
    siembras = db.query(SiembraCocina).order_by(SiembraCocina.fecha.desc()).limit(10).all()
    return templates.TemplateResponse(request, "ofrendas/lista.html", ctx(
        request, cultos=cultos, siembras=siembras,
    ))


@app.post("/ofrendas/culto")
async def culto_crear(
    request: Request,
    tipo: str = Form(...), fecha: str = Form(...), descripcion: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    f = _fecha(fecha)
    if not f:
        return _redir("/ofrendas", error="Fecha inválida.")
    tipo = tipo if tipo in TIPOS_CULTO else "especial"
    existente = db.query(Culto).filter(Culto.fecha == f, Culto.tipo == tipo).first()
    if existente:
        return _redir(f"/ofrendas/{existente.id}", ok="Ese culto ya existía; te llevamos a él.")
    c = Culto(tipo=tipo, fecha=f, descripcion=descripcion.strip()[:200])
    db.add(c); db.commit()
    return RedirectResponse(url=f"/ofrendas/{c.id}", status_code=303)


@app.get("/ofrendas/{culto_id}")
async def culto_detalle(request: Request, culto_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    culto = db.get(Culto, culto_id)
    if not culto:
        return RedirectResponse(url="/ofrendas", status_code=303)
    return templates.TemplateResponse(request, "ofrendas/culto_detalle.html", ctx(
        request, culto=culto,
        total=sum(o.monto for o in culto.ofrendas if not o.anulado),
    ))


@app.post("/ofrendas/{culto_id}/registrar")
async def ofrenda_registrar(
    request: Request, culto_id: int,
    monto: str = Form(...), concepto: str = Form("ofrenda"),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    if not db.get(Culto, culto_id):
        return _redir("/ofrendas", error="Culto no encontrado.")
    v = _monto(monto)
    if v is None:
        return _redir(f"/ofrendas/{culto_id}", error="Monto inválido: debe ser mayor a 0 y menor a S/ 1,000,000.")
    o = Ofrenda(
        culto_id=culto_id, monto=v,
        concepto=concepto if concepto in CONCEPTOS_OFRENDA else "ofrenda",
        registrado_por_id=_uid(u), hora=ahora_lima().strftime("%H:%M"),
    )
    db.add(o); db.flush()
    _audit(db, u, "crear", "ofrenda", o.id, f"S/ {v:.2f} culto {culto_id}")
    db.commit()
    return _redir(f"/ofrendas/{culto_id}", ok=f"Registrado S/ {v:.2f}.")


@app.post("/ofrendas/registro/{ofrenda_id}/anular")
async def ofrenda_anular(
    request: Request, ofrenda_id: int, motivo: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    o = db.get(Ofrenda, ofrenda_id)
    if not o:
        return _redir("/ofrendas", error="Registro no encontrado.")
    if not motivo.strip():
        return _redir(f"/ofrendas/{o.culto_id}", error="Indica el motivo de la anulación.")
    if not o.anulado:
        o.anulado = True
        o.anulado_por_id = _uid(u)
        o.anulado_motivo = motivo.strip()[:200]
        _audit(db, u, "anular", "ofrenda", o.id, f"S/ {o.monto:.2f} — {o.anulado_motivo}")
        db.commit()
    return _redir(f"/ofrendas/{o.culto_id}", ok="Registro anulado (queda en el historial).")


@app.post("/ofrendas/siembra")
async def siembra_registrar(
    request: Request,
    fecha: str = Form(...), monto: str = Form(...), descripcion: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    f = _fecha(fecha)
    v = _monto(monto)
    if not f or v is None:
        return _redir("/ofrendas", error="Revisa la fecha y el monto de la siembra.")
    s = SiembraCocina(fecha=f, monto=v, descripcion=descripcion.strip()[:200], registrado_por_id=_uid(u))
    db.add(s); db.flush()
    _audit(db, u, "crear", "siembra", s.id, f"S/ {v:.2f}")
    db.commit()
    return _redir("/ofrendas", ok=f"Siembra de S/ {v:.2f} registrada.")


# ═══════════════════════════════════════════════════════════════════════════════
# API — verificar persona por DNI (para el formulario de células)
# ═══════════════════════════════════════════════════════════════════════════════

_RENIEC_HITS: dict[str, list[float]] = {}


def _api_user(request: Request) -> dict | None:
    return request.session.get("usuario")


@app.get("/api/personas/dni/{dni}")
async def api_persona_dni(request: Request, dni: str, db: Session = Depends(get_db)):
    u = _api_user(request)
    if not u:
        return JSONResponse({"error": "Inicia sesión."}, status_code=401)
    p = db.query(Persona).filter(Persona.dni == dni.strip(), Persona.activo == True).first()
    if not p:
        return JSONResponse({"encontrado": False})
    visibles = {c.id for c in _celulas_visibles(db, u)}
    return JSONResponse({
        "encontrado": True,
        "nombre": p.nombre_completo,
        "celula": p.celula.nombre_casa if p.celula else None,
        "celulas_lider": [{"id": c.id, "nombre": c.nombre_casa}
                          for c in p.celulas if c.activa and c.id in visibles],
    })


@app.get("/api/reniec/{dni}")
async def reniec_consulta(request: Request, dni: str):
    u = _api_user(request)
    if not u:
        return JSONResponse({"ok": False, "error": "Inicia sesión."}, status_code=401)
    # Límite: 30 consultas por usuario cada 10 minutos (el token RENIEC tiene costo).
    ahora = time.time()
    hits = [t for t in _RENIEC_HITS.get(str(u["persona_id"]), []) if ahora - t < 600]
    if len(hits) >= 30:
        return JSONResponse({"ok": False, "error": "Demasiadas consultas. Espera unos minutos."}, status_code=429)
    hits.append(ahora)
    _RENIEC_HITS[str(u["persona_id"])] = hits

    token = os.getenv("RENIEC_TOKEN", "")
    if not token:
        return JSONResponse({"ok": False, "error": "Sin token RENIEC configurado"}, status_code=503)
    if not dni.isdigit() or len(dni) != 8:
        return JSONResponse({"ok": False, "error": "DNI debe tener 8 dígitos"}, status_code=400)
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(
                "https://api.decolecta.com/v1/reniec/dni",
                params={"numero": dni},
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
        if r.status_code == 200:
            data = r.json()
            return JSONResponse({
                "ok": True,
                "nombre": data.get("first_name", ""),
                "apellido_paterno": data.get("first_last_name", ""),
                "apellido_materno": data.get("second_last_name", ""),
                "nombre_completo": data.get("full_name", ""),
            })
        return JSONResponse({"ok": False, "error": "DNI no encontrado en RENIEC"}, status_code=404)
    except Exception:
        return JSONResponse({"ok": False, "error": "Error al consultar RENIEC"}, status_code=502)


@app.post("/api/personas/rapido")
async def persona_rapida(request: Request, db: Session = Depends(get_db)):
    """Crea una persona con datos mínimos (DNI + nombre) para regularizar después."""
    u = _api_user(request)
    if not u or not (es_staff(u) or _celulas_visibles(db, u)):
        return JSONResponse({"ok": False, "error": "Sin permiso para registrar personas."}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Datos inválidos."}, status_code=400)
    dni = str(data.get("dni", "")).strip()
    nombre = str(data.get("nombre", "")).strip()[:100]
    if not nombre or not dni.isdigit() or not (8 <= len(dni) <= 12):
        return JSONResponse({"ok": False, "error": "DNI (8 a 12 dígitos) y nombre son requeridos"}, status_code=400)

    existente = db.query(Persona).filter(Persona.dni == dni).first()
    if existente:
        return JSONResponse({
            "ok": True, "ya_existia": True,
            "persona_id": existente.id, "nombre": existente.nombre_completo,
        })

    p = Persona(dni=dni, nombre=nombre, apellido="")
    db.add(p); db.flush()
    db.add(ProcesoEspiritual(persona_id=p.id, etapa="visitante"))
    db.add(EtapaHistorial(persona_id=p.id, etapa="visitante", motivo="Registro rápido",
                          registrado_por_id=_uid(u)))
    _audit(db, u, "crear", "persona", p.id, f"Registro rápido {dni}")
    db.commit()
    return JSONResponse({
        "ok": True, "ya_existia": False,
        "persona_id": p.id, "nombre": p.nombre_completo,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# ENCUENTRO
# ═══════════════════════════════════════════════════════════════════════════════

ROLES_ENCUENTRO = ("lider_g1", "lider_g2", "encargado_encuentro", "encargado_pre_post")
METODOS_PAGO = ("efectivo", "yape", "plin", "transferencia")


def _monto0(valor) -> float | None:
    """Como _monto pero acepta 0 (campo opcional). None si es inválido."""
    try:
        if float(valor or 0) == 0:
            return 0.0
    except (TypeError, ValueError):
        return None
    return _monto(valor)


def _pagado(ins: InscripcionEncuentro) -> float:
    return round(sum(pa.monto for pa in ins.pagos if not pa.anulado), 2)


@app.get("/encuentro")
async def encuentro_lista(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, *ROLES_ENCUENTRO)
    if redir:
        return redir
    grupos = db.query(GrupoEncuentro).order_by(GrupoEncuentro.id.desc()).all()
    return templates.TemplateResponse(request, "encuentro/lista.html", ctx(
        request, grupos=grupos,
    ))


@app.post("/encuentro/nuevo")
async def encuentro_nuevo(
    request: Request,
    nombre: str = Form(...),
    fecha_apertura: str = Form(""),
    fecha_encuentro: str = Form(""),
    costo: str = Form("0"),
    notas: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, *ROLES_ENCUENTRO)
    if redir:
        return redir
    if not nombre.strip():
        return _redir("/encuentro", error="Ponle un nombre al grupo.")
    c = _monto0(costo)
    if c is None:
        return _redir("/encuentro", error="El costo no es válido.")
    g = GrupoEncuentro(
        nombre=nombre.strip()[:100],
        encargado_id=_uid(u),
        fecha_apertura=_fecha(fecha_apertura),
        fecha_encuentro=_fecha(fecha_encuentro),
        costo=c,
        notas=notas.strip(),
    )
    db.add(g); db.flush()
    _audit(db, u, "crear", "grupo_encuentro", g.id, g.nombre)
    db.commit()
    return RedirectResponse(url=f"/encuentro/{g.id}", status_code=303)


@app.get("/encuentro/{grupo_id}")
async def encuentro_detalle(request: Request, grupo_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, *ROLES_ENCUENTRO)
    if redir:
        return redir
    g = db.get(GrupoEncuentro, grupo_id)
    if not g:
        return RedirectResponse(url="/encuentro", status_code=303)
    total_pagado = sum(_pagado(ins) for ins in g.inscripciones)
    por_cobrar = sum(max((g.costo or 0) - _pagado(ins), 0)
                     for ins in g.inscripciones if ins.estado != "retirado")
    return templates.TemplateResponse(request, "encuentro/detalle.html", ctx(
        request, g=g, total_pagado=total_pagado, por_cobrar=por_cobrar,
        pagado_fn=_pagado, ESTADOS=ESTADOS_ENCUENTRO, METODOS=METODOS_PAGO,
    ))


@app.post("/encuentro/{grupo_id}/editar")
async def encuentro_editar(
    request: Request, grupo_id: int,
    nombre: str = Form(...), fecha_apertura: str = Form(""), fecha_encuentro: str = Form(""),
    costo: str = Form("0"), notas: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, *ROLES_ENCUENTRO)
    if redir:
        return redir
    g = db.get(GrupoEncuentro, grupo_id)
    if not g:
        return _redir("/encuentro", error="Grupo no encontrado.")
    c = _monto0(costo)
    if c is None:
        return _redir(f"/encuentro/{grupo_id}", error="El costo no es válido.")
    g.nombre = nombre.strip()[:100] or g.nombre
    g.fecha_apertura = _fecha(fecha_apertura)
    g.fecha_encuentro = _fecha(fecha_encuentro)
    g.costo = c
    g.notas = notas.strip()
    _audit(db, u, "editar", "grupo_encuentro", g.id, f"{g.nombre} costo={c}")
    db.commit()
    return _redir(f"/encuentro/{grupo_id}", ok="Datos del grupo actualizados.")


@app.post("/encuentro/{grupo_id}/inscribir")
async def encuentro_inscribir(
    request: Request, grupo_id: int,
    dni: str = Form(...),
    talla_polo: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, *ROLES_ENCUENTRO)
    if redir:
        return redir
    g = db.get(GrupoEncuentro, grupo_id)
    if not g:
        return RedirectResponse(url="/encuentro", status_code=303)
    if g.estado in ("completado", "cerrado"):
        return _redir(f"/encuentro/{grupo_id}", error="Este grupo ya está cerrado para inscripciones.")

    persona = db.query(Persona).filter(Persona.dni == dni.strip()).first()
    if not persona:
        return _redir(f"/encuentro/{grupo_id}",
                      error="DNI no encontrado. Regístralo primero en Personas → Nueva persona.")
    ya = db.query(InscripcionEncuentro).filter(
        InscripcionEncuentro.grupo_id == grupo_id,
        InscripcionEncuentro.persona_id == persona.id,
    ).first()
    if ya:
        if ya.estado == "retirado":
            ya.estado = "inscrito"
            db.commit()
            return _redir(f"/encuentro/{grupo_id}", ok=f"{persona.nombre_completo} fue reincorporado.")
        return _redir(f"/encuentro/{grupo_id}", error="Esa persona ya está inscrita en este grupo.")

    talla = talla_polo if talla_polo in ("XS", "S", "M", "L", "XL", "XXL") else ""
    db.add(InscripcionEncuentro(persona_id=persona.id, grupo_id=grupo_id, talla_polo=talla))
    if talla and not persona.talla_polo:
        persona.talla_polo = talla
    if persona.proceso and persona.proceso.etapa == "visitante":
        _cambiar_etapa(db, persona, "pre_encuentro", u, f"Inscrito en {g.nombre}")
    db.commit()
    return _redir(f"/encuentro/{grupo_id}", ok=f"{persona.nombre_completo} inscrito.")


@app.post("/encuentro/inscripciones/{ins_id}/pago")
async def encuentro_pago(
    request: Request, ins_id: int,
    concepto: str = Form(""),
    monto: str = Form(...),
    metodo: str = Form("efectivo"),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, *ROLES_ENCUENTRO, "tesorero")
    if redir:
        return redir
    ins = db.get(InscripcionEncuentro, ins_id)
    if not ins:
        return RedirectResponse(url="/encuentro", status_code=303)
    v = _monto(monto)
    if v is None:
        return _redir(f"/encuentro/{ins.grupo_id}", error="Monto inválido.")
    pa = PagoEncuentro(
        inscripcion_id=ins_id,
        concepto=concepto.strip()[:80] or "Pago encuentro",
        monto=v,
        metodo=metodo if metodo in METODOS_PAGO else "efectivo",
        fecha=ahora_lima(),
        registrado_por_id=_uid(u),
    )
    db.add(pa); db.flush()
    _audit(db, u, "crear", "pago_encuentro", pa.id, f"S/ {v:.2f} insc {ins_id}")
    db.commit()
    return _redir(f"/encuentro/{ins.grupo_id}", ok=f"Pago de S/ {v:.2f} registrado.")


@app.post("/encuentro/pagos/{pago_id}/anular")
async def encuentro_pago_anular(
    request: Request, pago_id: int, motivo: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "encargado_encuentro", "tesorero")
    if redir:
        return redir
    pa = db.get(PagoEncuentro, pago_id)
    if not pa:
        return _redir("/encuentro", error="Pago no encontrado.")
    gid = pa.inscripcion.grupo_id
    if not motivo.strip():
        return _redir(f"/encuentro/{gid}", error="Indica el motivo de la anulación.")
    if not pa.anulado:
        pa.anulado = True
        pa.anulado_por_id = _uid(u)
        pa.anulado_motivo = motivo.strip()[:200]
        _audit(db, u, "anular", "pago_encuentro", pa.id, f"S/ {pa.monto:.2f} — {pa.anulado_motivo}")
        db.commit()
    return _redir(f"/encuentro/{gid}", ok="Pago anulado (queda en el historial).")


@app.post("/encuentro/inscripciones/{ins_id}/completar")
async def encuentro_completar(request: Request, ins_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, *ROLES_ENCUENTRO)
    if redir:
        return redir
    ins = db.get(InscripcionEncuentro, ins_id)
    if not ins:
        return RedirectResponse(url="/encuentro", status_code=303)
    ins.estado = "completado"
    p = ins.persona
    if p and p.proceso and p.proceso.etapa in ("visitante", "grupo_encuentro", "pre_encuentro", "encuentro_dios"):
        _cambiar_etapa(db, p, "post_encuentro", u, f"Completó {ins.grupo.nombre}")
    ya_en_cola = db.query(PendienteMatricula).filter(
        PendienteMatricula.persona_id == ins.persona_id,
        PendienteMatricula.estado == "pendiente",
    ).first()
    tiene_matricula = db.query(Matricula).filter(
        Matricula.persona_id == ins.persona_id,
        Matricula.estado.in_(("activo", "por_graduarse")),
    ).first()
    if not ya_en_cola and not tiene_matricula and ins.persona_id:
        db.add(PendienteMatricula(
            persona_id=ins.persona_id,
            inscripcion_encuentro_id=ins.id,
            nivel_sugerido="Nivel 1",
        ))
    db.commit()
    return _redir(f"/encuentro/{ins.grupo_id}", ok="Completado — la persona pasó a la cola de matrícula.")


@app.post("/encuentro/inscripciones/{ins_id}/retirar")
async def encuentro_retirar(request: Request, ins_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, *ROLES_ENCUENTRO)
    if redir:
        return redir
    ins = db.get(InscripcionEncuentro, ins_id)
    if not ins:
        return RedirectResponse(url="/encuentro", status_code=303)
    ins.estado = "retirado"
    db.commit()
    return _redir(f"/encuentro/{ins.grupo_id}", ok="Inscripción retirada.")


@app.post("/encuentro/{grupo_id}/estado")
async def encuentro_estado(
    request: Request, grupo_id: int,
    estado: str = Form(...),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, *ROLES_ENCUENTRO)
    if redir:
        return redir
    g = db.get(GrupoEncuentro, grupo_id)
    if not g:
        return _redir("/encuentro", error="Grupo no encontrado.")
    if estado not in ESTADOS_ENCUENTRO:
        return _redir(f"/encuentro/{grupo_id}", error="Estado inválido.")
    g.estado = estado
    _audit(db, u, "estado", "grupo_encuentro", g.id, estado)
    db.commit()
    return _redir(f"/encuentro/{grupo_id}", ok="Estado actualizado.")


# ═══════════════════════════════════════════════════════════════════════════════
# ASISTENCIA A CULTOS
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/cultos/{culto_id}/asistencia")
async def culto_asistencia_get(request: Request, culto_id: int, db: Session = Depends(get_db)):
    u, redir = require_staff(request)
    if redir:
        return redir
    culto = db.get(Culto, culto_id)
    if not culto:
        return RedirectResponse(url="/dashboard", status_code=303)
    asistencias = (db.query(AsistenciaCulto).filter(AsistenciaCulto.culto_id == culto_id)
                   .order_by(AsistenciaCulto.id.desc()).all())
    return templates.TemplateResponse(request, "cultos/asistencia.html", {
        "request": request, "culto": culto, "asistencias": asistencias,
    })


@app.post("/cultos/{culto_id}/asistencia")
async def culto_asistencia_post(request: Request, culto_id: int, db: Session = Depends(get_db)):
    u = request.session.get("usuario")
    if not es_staff(u):
        return JSONResponse({"ok": False, "error": "Sin permiso. Inicia sesión."}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Datos inválidos."}, status_code=400)
    culto = db.get(Culto, culto_id)
    if not culto:
        return JSONResponse({"ok": False, "error": "Culto no encontrado"}, status_code=404)
    dni = str(data.get("dni", "")).strip()
    nombre = str(data.get("nombre", "")).strip()[:150]

    def _total():
        return db.query(AsistenciaCulto).filter(AsistenciaCulto.culto_id == culto_id).count()

    if not dni and nombre:   # visita sin DNI
        db.add(AsistenciaCulto(culto_id=culto_id, nombre_visitante=nombre, tipo="visitante"))
        db.commit()
        return JSONResponse({"ok": True, "ya_registrado": False, "nombre": nombre,
                             "tipo": "visitante", "total": _total()})

    persona = db.query(Persona).filter(Persona.dni == dni).first() if dni else None
    if not persona:
        return JSONResponse({"ok": False, "no_encontrado": True,
                             "error": "DNI no registrado. Si es visita, regístrala por nombre abajo."})
    ya = db.query(AsistenciaCulto).filter(
        AsistenciaCulto.culto_id == culto_id,
        AsistenciaCulto.persona_id == persona.id,
    ).first()
    if ya:
        return JSONResponse({"ok": True, "ya_registrado": True, "nombre": persona.nombre_completo})
    etapa = persona.proceso.etapa if persona.proceso else "visitante"
    tipo = "visitante" if etapa == "visitante" else "miembro"
    db.add(AsistenciaCulto(culto_id=culto_id, persona_id=persona.id, tipo=tipo))
    db.commit()
    return JSONResponse({"ok": True, "ya_registrado": False, "nombre": persona.nombre_completo,
                         "tipo": tipo, "total": _total()})


# ═══════════════════════════════════════════════════════════════════════════════
# RED G12
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/g12")
async def g12_arbol(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    return templates.TemplateResponse(request, "g12/arbol.html", ctx(request))


@app.get("/api/g12/arbol")
async def g12_arbol_json(request: Request, db: Session = Depends(get_db)):
    u = check_auth(request)
    if not u:
        return JSONResponse({"error": "No autenticado"}, status_code=401)
    lideres = db.query(LiderG12).filter(LiderG12.activo == True).all()
    nodes = {}
    for l in lideres:
        celulas_count = db.query(Celula).filter(Celula.lider_id == l.persona_id, Celula.activa == True).count()
        nodes[l.persona_id] = {
            "id": l.persona_id,
            "nombre": l.persona.nombre_completo if l.persona else f"#{l.persona_id}",
            "generacion": l.generacion,
            "supervisor_id": l.supervisor_id,
            "celulas": celulas_count,
            "etapa": l.persona.proceso.etapa if l.persona and l.persona.proceso else "",
            "children": [],
        }
    roots = []
    for l in lideres:
        node = nodes[l.persona_id]
        if l.supervisor_id and l.supervisor_id in nodes:
            nodes[l.supervisor_id]["children"].append(node)
        elif not l.supervisor_id:
            roots.append(node)
    return JSONResponse(roots)


# ═══════════════════════════════════════════════════════════════════════════════
# AGENDA
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/agenda")
async def agenda(request: Request, mes: int = 0, anio: int = 0, db: Session = Depends(get_db)):
    u = check_auth(request)
    if not u:
        return redirect_login()
    import calendar as cal_mod
    hoy = hoy_lima()
    mes_actual = mes if 1 <= mes <= 12 else hoy.month
    anio_actual = anio if anio >= 2020 else hoy.year
    primer_dia = date(anio_actual, mes_actual, 1)
    ultimo_dia = date(anio_actual, mes_actual, cal_mod.monthrange(anio_actual, mes_actual)[1])
    eventos = db.query(Evento).filter(
        Evento.fecha_inicio >= primer_dia,
        Evento.fecha_inicio <= ultimo_dia,
    ).order_by(Evento.fecha_inicio).all()
    primer_semana_dia = primer_dia.weekday()
    MESES = ["","Enero","Febrero","Marzo","Abril","Mayo","Junio",
             "Julio","Agosto","Septiembre","Octubre","Noviembre","Diciembre"]
    return templates.TemplateResponse(request, "agenda/lista.html", ctx(
        request,
        eventos=eventos,
        mes=mes_actual, anio=anio_actual,
        hoy=hoy,
        primer_dia=primer_dia,
        ultimo_dia=ultimo_dia,
        dias_mes=ultimo_dia.day,
        primer_semana_dia=primer_semana_dia,
        MESES=MESES,
        mes_anterior=(primer_dia - timedelta(days=1)),
        mes_siguiente=(ultimo_dia + timedelta(days=1)),
    ))


@app.post("/agenda/nuevo")
async def agenda_nuevo(
    request: Request,
    titulo: str = Form(...),
    descripcion: str = Form(""),
    fecha_inicio: str = Form(...),
    fecha_fin: str = Form(""),
    hora_inicio: str = Form(""),
    hora_fin: str = Form(""),
    tipo: str = Form("general"),
    lugar: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_staff(request)
    if redir:
        return redir
    fi = _fecha(fecha_inicio)
    ff = _fecha(fecha_fin)
    if not titulo.strip() or not fi:
        return _redir("/agenda", error="El evento necesita título y fecha de inicio.")
    if ff and ff < fi:
        return _redir("/agenda", error="La fecha de fin no puede ser anterior al inicio.")
    ev = Evento(
        titulo=titulo.strip()[:200],
        descripcion=descripcion.strip(),
        fecha_inicio=fi, fecha_fin=ff,
        hora_inicio=hora_inicio[:10], hora_fin=hora_fin[:10],
        tipo=tipo if tipo in ("culto", "reunion", "retiro", "conferencia", "general") else "general",
        lugar=lugar.strip()[:200],
        responsable_id=_uid(u),
    )
    db.add(ev); db.flush()
    _audit(db, u, "crear", "evento", ev.id, ev.titulo)
    db.commit()
    return RedirectResponse(url=f"/agenda?mes={ev.fecha_inicio.month}&anio={ev.fecha_inicio.year}", status_code=303)


@app.post("/agenda/{evento_id}/eliminar")
async def agenda_eliminar(request: Request, evento_id: int, db: Session = Depends(get_db)):
    u, redir = require_admin(request)
    if redir:
        return redir
    ev = db.query(Evento).filter(Evento.id == evento_id).first()
    if ev:
        mes, anio = ev.fecha_inicio.month, ev.fecha_inicio.year
        db.delete(ev); db.commit()
        return RedirectResponse(url=f"/agenda?mes={mes}&anio={anio}", status_code=303)
    return RedirectResponse(url="/agenda", status_code=303)


# ═══════════════════════════════════════════════════════════════════════════════
# EXPORTACION
# ═══════════════════════════════════════════════════════════════════════════════

def _xlsx_response(wb, filename: str) -> StreamingResponse:
    buf = io.BytesIO()
    wb.save(buf); buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.get("/export/personas")
async def export_personas(request: Request, db: Session = Depends(get_db)):
    u, redir = require_admin(request)
    if redir:
        return redir
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Personas"
    ws.append(["DNI","Nombre","Apellido","Telefono","Email","Etapa","Roles","F. Nacimiento","Registro"])
    for p in db.query(Persona).order_by(Persona.apellido).all():
        roles = ", ".join(r.rol for r in p.roles if r.activo)
        etapa = p.proceso.etapa if p.proceso else ""
        ws.append([
            p.dni, p.nombre, p.apellido, p.telefono or "", p.email or "",
            etapa, roles,
            p.fecha_nacimiento.strftime("%d/%m/%Y") if p.fecha_nacimiento else "",
            p.fecha_registro.strftime("%d/%m/%Y") if p.fecha_registro else "",
        ])
    return _xlsx_response(wb, "personas.xlsx")


@app.get("/export/celulas")
async def export_celulas(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "lider_g1", "lider_g2")
    if redir:
        return redir
    ids = [c.id for c in _celulas_visibles(db, u, incluir_inactivas=True)]
    q = db.query(ReporteCelula)
    if not _es_admin(u):
        q = q.filter(ReporteCelula.celula_id.in_(ids or [-1]))
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Reportes Celula"
    ws.append(["Fecha", "Lider", "Celula", "Tema", "Modalidad", "Asistentes", "Nuevos", "Ofrenda"])
    for r in q.order_by(ReporteCelula.fecha.desc()).all():
        ws.append([
            r.fecha.strftime("%d/%m/%Y") if r.fecha else "",
            r.lider_nombre or "", r.celula.nombre_casa if r.celula else "",
            r.tema or "", r.modalidad or "",
            r.total_asistentes or 0, r.total_nuevos or 0,
            r.ofrenda or 0,
        ])
    return _xlsx_response(wb, "reportes_celula.xlsx")


@app.get("/export/ofrendas")
async def export_ofrendas(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Ofrendas culto"
    ws.append(["Fecha", "Tipo Culto", "Concepto", "Monto", "Hora", "Registrado por", "Estado", "Motivo anulación"])
    for o in db.query(Ofrenda).order_by(Ofrenda.id.desc()).all():
        ws.append([
            o.culto.fecha.strftime("%d/%m/%Y") if o.culto else "",
            o.culto.tipo if o.culto else "",
            o.concepto or "", o.monto or 0, o.hora or "",
            o.registrado_por.nombre_completo if o.registrado_por else "",
            "ANULADO" if o.anulado else "válido", o.anulado_motivo or "",
        ])
    ws2 = wb.create_sheet("Siembra Cocina")
    ws2.append(["Fecha", "Descripcion", "Monto"])
    for s in db.query(SiembraCocina).order_by(SiembraCocina.fecha.desc()).all():
        ws2.append([s.fecha.strftime("%d/%m/%Y"), s.descripcion or "", s.monto or 0])
    ws3 = wb.create_sheet("Ofrendas celulas")
    ws3.append(["Fecha", "Celula", "Lider", "Ofrenda"])
    for r in db.query(ReporteCelula).filter(ReporteCelula.ofrenda > 0).order_by(ReporteCelula.fecha.desc()).all():
        ws3.append([r.fecha.strftime("%d/%m/%Y") if r.fecha else "",
                    r.celula.nombre_casa if r.celula else "", r.lider_nombre or "", r.ofrenda or 0])
    return _xlsx_response(wb, "ofrendas.xlsx")


@app.get("/export/diezmos")
async def export_diezmos(request: Request, anio: int = 0, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    anio = anio or hoy_lima().year
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = f"Diezmos {anio}"
    ws.append(["Fecha", "DNI", "Persona", "Monto", "Observación", "Registrado por", "Estado", "Motivo anulación"])
    for d in db.query(Diezmo).filter(Diezmo.anio == anio).order_by(Diezmo.fecha).all():
        ws.append([
            d.fecha.strftime("%d/%m/%Y"),
            d.persona.dni if d.persona else "", d.persona.nombre_completo if d.persona else "",
            d.monto, d.notas or "",
            d.registrador.nombre_completo if d.registrador else "",
            "ANULADO" if d.anulado else "válido", d.anulado_motivo or "",
        ])
    # Resumen por persona y mes (solo válidos)
    ws2 = wb.create_sheet("Resumen por persona")
    ws2.append(["Persona"] + [f"M{m:02d}" for m in range(1, 13)] + ["Total"])
    resumen: dict[str, list[float]] = {}
    for d in db.query(Diezmo).filter(Diezmo.anio == anio, Diezmo.anulado == False).all():
        fila = resumen.setdefault(d.persona.nombre_completo if d.persona else "?", [0.0] * 12)
        fila[(d.mes or d.fecha.month) - 1] += d.monto
    for nombre, meses in sorted(resumen.items()):
        ws2.append([nombre] + [round(v, 2) for v in meses] + [round(sum(meses), 2)])
    return _xlsx_response(wb, f"diezmos_{anio}.xlsx")


@app.get("/export/encuentro")
async def export_encuentro(request: Request, grupo_id: int = 0, db: Session = Depends(get_db)):
    u, redir = require_roles(request, *ROLES_ENCUENTRO, "tesorero")
    if redir:
        return redir
    q = db.query(GrupoEncuentro)
    if grupo_id:
        q = q.filter(GrupoEncuentro.id == grupo_id)
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Inscritos"
    ws.append(["Grupo", "Fecha encuentro", "DNI", "Persona", "Teléfono", "Talla polo", "Estado",
               "Costo", "Pagado", "Saldo"])
    ws2 = wb.create_sheet("Pagos")
    ws2.append(["Grupo", "Persona", "Fecha", "Concepto", "Método", "Monto", "Estado", "Motivo anulación"])
    for g in q.order_by(GrupoEncuentro.id.desc()).all():
        for ins in g.inscripciones:
            p = ins.persona
            pagado = _pagado(ins)
            ws.append([
                g.nombre, g.fecha_encuentro.strftime("%d/%m/%Y") if g.fecha_encuentro else "",
                p.dni if p else "", p.nombre_completo if p else "", p.telefono if p else "",
                ins.talla_polo or "", ins.estado, g.costo or 0, pagado,
                round(max((g.costo or 0) - pagado, 0), 2) if ins.estado != "retirado" else 0,
            ])
            for pa in ins.pagos:
                ws2.append([g.nombre, p.nombre_completo if p else "",
                            pa.fecha.strftime("%d/%m/%Y") if pa.fecha else "",
                            pa.concepto or "", pa.metodo or "", pa.monto,
                            "ANULADO" if pa.anulado else "válido", pa.anulado_motivo or ""])
    return _xlsx_response(wb, "encuentro.xlsx")


@app.get("/export/notas/{salon_id}")
async def export_notas_salon(request: Request, salon_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "maestro", "encargado_devocional")
    if redir:
        return redir
    salon = db.get(Salon, salon_id)
    if not _puede_salon(u, salon, devocional=True):
        return _redir("/escuela", error="No tienes acceso a ese salón.")
    matriculas = sorted(
        db.query(Matricula).filter(Matricula.salon_id == salon_id).all(),
        key=lambda m: m.persona.nombre_completo if m.persona else "",
    )
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    ws0 = wb.create_sheet("Resumen")
    ws0.append(["Alumno", "DNI", "Estado", "Asistencia", "Uniforme", "Devocional", "Oral", "Libro",
                "Exámenes", "Exposición", "Trabajo final", "NOTA OFICIAL"])
    for m in matriculas:
        c = componentes_nota(m)
        ws0.append([
            m.persona.nombre_completo if m.persona else "", m.persona.dni if m.persona else "", m.estado,
            *[("" if c.get(k) is None else c.get(k)) for k in
              ("asistencia", "uniforme", "devocional", "examen_oral", "control_libro",
               "examenes_mensuales", "exposicion", "trabajo_final")],
            "" if calcular_nota_oficial(m) is None else calcular_nota_oficial(m),
        ])
    for mes_num in [1, 2, 3, 4]:
        ws = wb.create_sheet(f"Mes {mes_num}")
        header = ["Alumno", "DNI"]
        for s in [1, 2, 3, 4]:
            header += [f"S{s}-Asist", f"S{s}-Unif", f"S{s}-Oral", f"S{s}-Libro"]
        header += ["Examen"]
        if mes_num == 4:
            header += ["Exposición"]
        ws.append(header)
        for m in matriculas:
            row = [m.persona.nombre_completo if m.persona else "", m.persona.dni if m.persona else ""]
            nsmap = {ns.semana: ns for ns in m.notas_semana if ns.mes == mes_num}
            for s in [1, 2, 3, 4]:
                ns = nsmap.get(s)
                row += [
                    ns.asistencia if ns and ns.asistencia is not None else "",
                    ns.uniforme if ns and ns.uniforme is not None else "",
                    ns.eva_oral if ns and ns.eva_oral is not None else "",
                    ns.control_libro if ns and ns.control_libro is not None else "",
                ]
            em = next((e for e in m.examenes_mes if e.mes == mes_num), None)
            row += [em.nota if em and em.nota is not None else ""]
            if mes_num == 4:
                row += [em.exposicion if em and em.exposicion is not None else ""]
            ws.append(row)
    ws_dev = wb.create_sheet("Devocional")
    ws_dev.append(["Alumno", "DNI", "Fecha", "Mes", "Semana", "Trajo", "Completo"])
    for m in matriculas:
        for rd in sorted(m.devocionales, key=lambda x: x.fecha):
            ws_dev.append([
                m.persona.nombre_completo if m.persona else "",
                m.persona.dni if m.persona else "",
                rd.fecha.strftime("%d/%m/%Y"), rd.mes, rd.semana,
                "Sí" if rd.trajo else "No", "Sí" if rd.completo else "No",
            ])
    nombre_archivo = "notas_" + "".join(ch if ch.isalnum() else "_" for ch in (salon.nombre or str(salon.id))) + ".xlsx"
    return _xlsx_response(wb, nombre_archivo)


@app.get("/export/escuela")
async def export_escuela(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Matriculas"
    ws.append(["DNI", "Alumno", "Salon", "Nivel", "Estado", "Ingreso", "Deuda", "Abonado", "Saldo", "A favor", "Nota oficial"])
    for m in db.query(Matricula).order_by(Matricula.id.desc()).all():
        s = saldo_matricula(m)
        nota = calcular_nota_oficial(m)
        ws.append([
            m.persona.dni if m.persona else "",
            m.persona.nombre_completo if m.persona else "",
            m.salon.nombre if m.salon else "", m.salon.nivel if m.salon else "",
            m.estado,
            m.fecha_ingreso.strftime("%d/%m/%Y") if m.fecha_ingreso else "",
            s["deuda"], s["abonado"], s["pendiente"], s["a_favor"],
            "" if nota is None else nota,
        ])
    ws2 = wb.create_sheet("Abonos")
    ws2.append(["Fecha", "Alumno", "Salon", "Monto", "Método", "Registrado por", "Estado", "Motivo anulación"])
    for a in db.query(Abono).order_by(Abono.fecha.desc()).all():
        m = a.matricula
        ws2.append([
            a.fecha.strftime("%d/%m/%Y") if a.fecha else "",
            m.persona.nombre_completo if m and m.persona else "",
            m.salon.nombre if m and m.salon else "",
            a.monto, a.metodo or "",
            a.registrado_por.nombre_completo if a.registrado_por else "",
            "ANULADO" if a.anulado else "válido", a.anulado_motivo or "",
        ])
    return _xlsx_response(wb, "escuela.xlsx")


# ═══════════════════════════════════════════════════════════════════════════════
# FINANZAS — INGRESOS CONSOLIDADOS, EGRESOS Y CIERRE MENSUAL
# ═══════════════════════════════════════════════════════════════════════════════

FUENTES_INGRESO = {
    "ofrendas_culto": "Ofrendas de culto",
    "diezmos":        "Diezmos",
    "escuela":        "Escuela (abonos)",
    "encuentro":      "Encuentro (pagos)",
    "siembra":        "Siembra cocina",
    "celulas":        "Ofrendas de células",
}


def _ingresos_periodo(db: Session, desde: date, hasta: date) -> dict[str, float]:
    """Ingresos válidos (no anulados) por fuente entre dos fechas, ambas incluidas."""
    ini = datetime.combine(desde, datetime.min.time())
    fin = datetime.combine(hasta + timedelta(days=1), datetime.min.time())

    def _sum(q) -> float:
        return round(float(q.scalar() or 0), 2)

    return {
        "ofrendas_culto": _sum(db.query(func.sum(Ofrenda.monto)).join(Culto)
                               .filter(Culto.fecha >= desde, Culto.fecha <= hasta, Ofrenda.anulado == False)),
        "diezmos":        _sum(db.query(func.sum(Diezmo.monto))
                               .filter(Diezmo.fecha >= desde, Diezmo.fecha <= hasta, Diezmo.anulado == False)),
        "escuela":        _sum(db.query(func.sum(Abono.monto))
                               .filter(Abono.fecha >= ini, Abono.fecha < fin, Abono.anulado == False)),
        "encuentro":      _sum(db.query(func.sum(PagoEncuentro.monto))
                               .filter(PagoEncuentro.fecha >= ini, PagoEncuentro.fecha < fin,
                                       PagoEncuentro.anulado == False)),
        "siembra":        _sum(db.query(func.sum(SiembraCocina.monto))
                               .filter(SiembraCocina.fecha >= desde, SiembraCocina.fecha <= hasta)),
        "celulas":        _sum(db.query(func.sum(ReporteCelula.ofrenda))
                               .filter(ReporteCelula.fecha >= desde, ReporteCelula.fecha <= hasta)),
    }


def _egresos_periodo(db: Session, desde: date, hasta: date) -> dict[str, float]:
    filas = (db.query(Egreso.categoria, func.sum(Egreso.monto))
             .filter(Egreso.fecha >= desde, Egreso.fecha <= hasta, Egreso.anulado == False)
             .group_by(Egreso.categoria).all())
    return {cat: round(float(total or 0), 2) for cat, total in filas}


def _rango_mes(mes: int, anio: int) -> tuple[date, date]:
    import calendar as cal_mod
    return date(anio, mes, 1), date(anio, mes, cal_mod.monthrange(anio, mes)[1])


@app.get("/finanzas/egresos")
async def egresos_get(request: Request, mes: int = 0, anio: int = 0, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    hoy = hoy_lima()
    mes = mes if 1 <= mes <= 12 else hoy.month
    anio = anio if 2000 <= anio <= hoy.year + 1 else hoy.year
    desde, hasta = _rango_mes(mes, anio)
    egresos = (db.query(Egreso).filter(Egreso.fecha >= desde, Egreso.fecha <= hasta)
               .order_by(Egreso.fecha.desc(), Egreso.id.desc()).all())
    total = sum(e.monto for e in egresos if not e.anulado)
    return templates.TemplateResponse(request, "finanzas/egresos.html", ctx(
        request, egresos=egresos, total=total, mes=mes, anio=anio, anio_max=hoy.year + 1,
        today=hoy.isoformat(), CATEGORIAS=CATEGORIAS_EGRESO,
    ))


@app.post("/finanzas/egresos")
async def egresos_post(
    request: Request,
    fecha: str = Form(""), monto: str = Form(...), categoria: str = Form("otros"),
    descripcion: str = Form(...), comprobante: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    hoy = hoy_lima()
    f = _fecha(fecha, hoy)
    v = _monto(monto)
    if v is None or f is None or f > hoy:
        return _redir("/finanzas/egresos", error="Revisa el monto y la fecha (no puede ser futura).")
    if not descripcion.strip():
        return _redir("/finanzas/egresos", error="Describe en qué se gastó.")
    e = Egreso(fecha=f, monto=v, categoria=categoria if categoria in CATEGORIAS_EGRESO else "otros",
               descripcion=descripcion.strip()[:200], comprobante=comprobante.strip()[:60],
               registrado_por_id=_uid(u))
    db.add(e); db.flush()
    _audit(db, u, "crear", "egreso", e.id, f"S/ {v:.2f} {e.categoria}: {e.descripcion}")
    db.commit()
    return _redir(f"/finanzas/egresos?mes={f.month}&anio={f.year}", ok=f"Egreso de S/ {v:.2f} registrado.")


@app.post("/finanzas/egresos/{egreso_id}/anular")
async def egreso_anular(request: Request, egreso_id: int, motivo: str = Form(""), db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    e = db.get(Egreso, egreso_id)
    if not e:
        return _redir("/finanzas/egresos", error="Egreso no encontrado.")
    url = f"/finanzas/egresos?mes={e.fecha.month}&anio={e.fecha.year}"
    if not motivo.strip():
        return _redir(url, error="Indica el motivo de la anulación.")
    if not e.anulado:
        e.anulado = True
        e.anulado_por_id = _uid(u)
        e.anulado_motivo = motivo.strip()[:200]
        _audit(db, u, "anular", "egreso", e.id, f"S/ {e.monto:.2f} — {e.anulado_motivo}")
        db.commit()
    return _redir(url, ok="Egreso anulado (queda en el historial).")


def _datos_cierre(db: Session, mes: int, anio: int) -> dict:
    desde, hasta = _rango_mes(mes, anio)
    ingresos = _ingresos_periodo(db, desde, hasta)
    egresos = _egresos_periodo(db, desde, hasta)
    # Saldo inicial = todo lo acumulado antes del mes
    ini_hist = date(2000, 1, 1)
    previo_hasta = desde - timedelta(days=1)
    saldo_inicial = round(sum(_ingresos_periodo(db, ini_hist, previo_hasta).values())
                          - sum(_egresos_periodo(db, ini_hist, previo_hasta).values()), 2)
    total_ing = round(sum(ingresos.values()), 2)
    total_egr = round(sum(egresos.values()), 2)
    return {
        "mes": mes, "anio": anio, "desde": desde, "hasta": hasta,
        "ingresos": ingresos, "egresos": egresos,
        "total_ingresos": total_ing, "total_egresos": total_egr,
        "saldo_inicial": saldo_inicial,
        "resultado": round(total_ing - total_egr, 2),
        "saldo_final": round(saldo_inicial + total_ing - total_egr, 2),
    }


@app.get("/finanzas/cierre")
async def cierre_get(request: Request, mes: int = 0, anio: int = 0, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    hoy = hoy_lima()
    mes = mes if 1 <= mes <= 12 else hoy.month
    anio = anio if 2000 <= anio <= hoy.year + 1 else hoy.year
    return templates.TemplateResponse(request, "finanzas/cierre.html", ctx(
        request, c=_datos_cierre(db, mes, anio), anio_max=hoy.year + 1,
        FUENTES=FUENTES_INGRESO, CATEGORIAS=CATEGORIAS_EGRESO,
    ))


@app.get("/export/cierre")
async def export_cierre(request: Request, mes: int = 0, anio: int = 0, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    hoy = hoy_lima()
    mes = mes if 1 <= mes <= 12 else hoy.month
    anio = anio or hoy.year
    c = _datos_cierre(db, mes, anio)
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = f"Cierre {mes:02d}-{anio}"
    ws.append([f"CIERRE MENSUAL {mes:02d}/{anio}"])
    ws.append([])
    ws.append(["Saldo inicial", c["saldo_inicial"]])
    ws.append([])
    ws.append(["INGRESOS", ""])
    for k, nombre in FUENTES_INGRESO.items():
        ws.append([nombre, c["ingresos"].get(k, 0)])
    ws.append(["Total ingresos", c["total_ingresos"]])
    ws.append([])
    ws.append(["EGRESOS", ""])
    for k, nombre in CATEGORIAS_EGRESO.items():
        if c["egresos"].get(k):
            ws.append([nombre, c["egresos"][k]])
    ws.append(["Total egresos", c["total_egresos"]])
    ws.append([])
    ws.append(["Resultado del mes", c["resultado"]])
    ws.append(["Saldo final", c["saldo_final"]])
    ws.column_dimensions["A"].width = 30
    ws2 = wb.create_sheet("Detalle egresos")
    ws2.append(["Fecha", "Categoría", "Descripción", "Comprobante", "Monto", "Estado"])
    for e in db.query(Egreso).filter(Egreso.fecha >= c["desde"], Egreso.fecha <= c["hasta"]).order_by(Egreso.fecha).all():
        ws2.append([e.fecha.strftime("%d/%m/%Y"), CATEGORIAS_EGRESO.get(e.categoria, e.categoria),
                    e.descripcion, e.comprobante, e.monto, "ANULADO" if e.anulado else "válido"])
    return _xlsx_response(wb, f"cierre_{anio}_{mes:02d}.xlsx")


# ═══════════════════════════════════════════════════════════════════════════════
# CONSOLIDACIÓN — seguimiento de nuevos
# ═══════════════════════════════════════════════════════════════════════════════

ROLES_CONSOLIDACION = ("lider_g1", "lider_g2", "encargado_pre_post")
ETAPAS_CONSOLIDACION = ("visitante", "grupo_encuentro", "pre_encuentro", "encuentro_dios", "post_encuentro")
TIPOS_SEGUIMIENTO = ("llamada", "visita", "mensaje", "oracion")
RESULTADOS_SEGUIMIENTO = ("contactado", "no_contesta", "visitado", "asistira", "no_interesado", "pendiente", "atendido")


def _personas_consolidacion_q(db: Session, u: dict):
    q = (db.query(Persona).join(ProcesoEspiritual)
         .filter(Persona.activo == True, ProcesoEspiritual.etapa.in_(ETAPAS_CONSOLIDACION)))
    roles = set(u.get("roles", []))
    if _es_admin(u) or "encargado_pre_post" in roles:
        return q
    red = _red_ids(db, u["persona_id"])
    celulas = [c.id for c in _celulas_visibles(db, u, incluir_inactivas=True)] or [-1]
    return q.filter((Persona.consolidador_id.in_(red)) | (Persona.celula_id.in_(celulas)))


@app.get("/consolidacion")
async def consolidacion(request: Request, filtro: str = "", db: Session = Depends(get_db)):
    u, redir = require_roles(request, *ROLES_CONSOLIDACION)
    if redir:
        return redir
    hoy = hoy_lima()
    personas = _personas_consolidacion_q(db, u).order_by(Persona.fecha_registro.desc()).all()
    ids = [p.id for p in personas] or [-1]
    ultimos = dict(db.query(Seguimiento.persona_id, func.max(Seguimiento.fecha))
                   .filter(Seguimiento.persona_id.in_(ids)).group_by(Seguimiento.persona_id).all())
    filas = []
    for p in personas:
        ult = ultimos.get(p.id)
        dias = (hoy - ult).days if ult else None
        filas.append({"p": p, "ultimo": ult, "dias": dias,
                      "urgente": dias is None or dias > 7})
    if filtro == "mios":
        filas = [f for f in filas if f["p"].consolidador_id == u["persona_id"]]
    elif filtro == "sin_contacto":
        filas = [f for f in filas if f["urgente"]]
    pedidos = (db.query(Seguimiento).filter(Seguimiento.resultado == "pendiente",
                                            Seguimiento.persona_id.in_(
                                                [p.id for p in _personas_visibles_pedidos(db, u)] or [-1]))
               .order_by(Seguimiento.fecha.desc()).limit(50).all())
    return templates.TemplateResponse(request, "consolidacion.html", ctx(
        request, filas=filas, filtro=filtro, hoy=hoy.isoformat(), pedidos=pedidos,
        consolidadores=_lideres_asignables(db, u),
    ))


def _personas_visibles_pedidos(db: Session, u: dict) -> list[Persona]:
    """Pedidos de oración/Encuentro: de cualquier etapa, dentro del alcance del usuario."""
    q = db.query(Persona).filter(Persona.activo == True)
    if _es_admin(u) or "encargado_pre_post" in u.get("roles", []):
        return q.all()
    red = _red_ids(db, u["persona_id"])
    celulas = [c.id for c in _celulas_visibles(db, u, incluir_inactivas=True)] or [-1]
    return q.filter((Persona.consolidador_id.in_(red)) | (Persona.celula_id.in_(celulas))).all()


@app.post("/consolidacion/{persona_id}/seguimiento")
async def consolidacion_seguimiento(
    request: Request, persona_id: int,
    fecha: str = Form(""), tipo: str = Form("llamada"), resultado: str = Form("contactado"),
    notas: str = Form(""), volver: str = Form("/consolidacion"),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, *ROLES_CONSOLIDACION)
    if redir:
        return redir
    destino = volver if volver.startswith("/") and not volver.startswith("//") else "/consolidacion"
    p = db.get(Persona, persona_id)
    if not p:
        return _redir("/consolidacion", error="Persona no encontrada.")
    f = _fecha(fecha, hoy_lima())
    if f > hoy_lima():
        return _redir(destino, error="La fecha del seguimiento no puede ser futura.")
    db.add(Seguimiento(
        persona_id=p.id, consolidador_id=_uid(u), fecha=f,
        tipo=tipo if tipo in TIPOS_SEGUIMIENTO else "llamada",
        resultado=resultado if resultado in RESULTADOS_SEGUIMIENTO else "contactado",
        notas=notas.strip()[:500],
    ))
    if not p.consolidador_id:
        p.consolidador_id = _uid(u)
    db.commit()
    return _redir(destino, ok=f"Seguimiento de {p.nombre_completo} registrado.")


@app.post("/consolidacion/pedidos/{seg_id}/atender")
async def consolidacion_pedido_atender(request: Request, seg_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, *ROLES_CONSOLIDACION)
    if redir:
        return redir
    s = db.get(Seguimiento, seg_id)
    if s and s.resultado == "pendiente":
        s.resultado = "atendido"
        s.notas = (s.notas or "") + f"\n✔ Atendido por {u.get('nombre', '')} el {hoy_lima().strftime('%d/%m/%Y')}"
        db.commit()
    return _redir("/consolidacion", ok="Pedido marcado como atendido.")


# ═══════════════════════════════════════════════════════════════════════════════
# REPORTE SEMANAL PASTORAL
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/reportes/semanal")
async def reporte_semanal(request: Request, semana: str = "", db: Session = Depends(get_db)):
    u, redir = require_roles(request, "lider_g1", "lider_g2", "tesorero")
    if redir:
        return redir
    roles = set(u.get("roles", []))
    hoy = hoy_lima()
    ref = _fecha(semana, hoy) or hoy
    lunes = ref - timedelta(days=ref.weekday())
    domingo = lunes + timedelta(days=6)
    ini = datetime.combine(lunes, datetime.min.time())
    fin = datetime.combine(domingo + timedelta(days=1), datetime.min.time())
    ve_finanzas = _es_admin(u) or "tesorero" in roles
    ve_pastoral = _es_admin(u) or bool({"lider_g1", "lider_g2"} & roles)

    datos: dict = {"lunes": lunes, "domingo": domingo, "ve_finanzas": ve_finanzas, "ve_pastoral": ve_pastoral,
                   "anterior": (lunes - timedelta(days=7)).isoformat(),
                   "siguiente": (lunes + timedelta(days=7)).isoformat() if lunes + timedelta(days=7) <= hoy else ""}

    # Cultos de la semana con asistencia
    cultos = db.query(Culto).filter(Culto.fecha >= lunes, Culto.fecha <= domingo).order_by(Culto.fecha).all()
    asis = dict(db.query(AsistenciaCulto.culto_id, func.count(AsistenciaCulto.id))
                .filter(AsistenciaCulto.culto_id.in_([c.id for c in cultos] or [-1]))
                .group_by(AsistenciaCulto.culto_id).all())
    datos["cultos"] = [{"c": c, "asistentes": asis.get(c.id, 0),
                        "ofrenda": sum(o.monto for o in c.ofrendas if not o.anulado)} for c in cultos]

    if ve_pastoral:
        celulas = _celulas_visibles(db, u)
        reps = (db.query(ReporteCelula)
                .filter(ReporteCelula.celula_id.in_([c.id for c in celulas] or [-1]),
                        ReporteCelula.fecha >= lunes, ReporteCelula.fecha <= domingo).all())
        por_celula: dict[int, list] = {}
        for r in reps:
            por_celula.setdefault(r.celula_id, []).append(r)
        datos["celulas_ok"] = [{"c": c, "reportes": por_celula[c.id]} for c in celulas if c.id in por_celula]
        datos["celulas_sin"] = [c for c in celulas if c.id not in por_celula]
        datos["cel_asistentes"] = sum(r.total_asistentes or 0 for r in reps)
        datos["cel_nuevos"] = sum(r.total_nuevos or 0 for r in reps)

        # Personas nuevas registradas esta semana (en su alcance)
        nuevos_q = db.query(Persona).filter(Persona.fecha_registro >= ini, Persona.fecha_registro < fin)
        if not _es_admin(u):
            alcance = {p.id for p in _personas_visibles_pedidos(db, u)}
            datos["nuevos"] = [p for p in nuevos_q.all() if p.id in alcance]
        else:
            datos["nuevos"] = nuevos_q.order_by(Persona.fecha_registro.desc()).all()

        # Alertas de ausencia: venían a culto (últimas 8 semanas) y no han venido en las últimas 3
        hace8 = lunes - timedelta(weeks=8)
        hace3 = domingo - timedelta(weeks=3)
        ultima = dict(db.query(AsistenciaCulto.persona_id, func.max(Culto.fecha))
                      .join(Culto).filter(AsistenciaCulto.persona_id.isnot(None), Culto.fecha >= hace8)
                      .group_by(AsistenciaCulto.persona_id).all())
        ausentes_ids = [pid for pid, f in ultima.items() if f < hace3]
        ausentes = db.query(Persona).filter(Persona.id.in_(ausentes_ids or [-1]), Persona.activo == True).all()
        if not _es_admin(u):
            alcance = {p.id for p in _personas_visibles_pedidos(db, u)}
            ausentes = [p for p in ausentes if p.id in alcance]
        datos["ausentes"] = sorted(({"p": p, "ultima": ultima[p.id]} for p in ausentes), key=lambda x: x["ultima"])

        # Crecimiento por red G12 (cada líder de 1ª generación visible y su red)
        if _es_admin(u):
            raices = [l.persona for l in db.query(LiderG12).filter(LiderG12.activo == True,
                                                                     LiderG12.generacion == 1).all() if l.persona]
        else:
            raices = [_persona_actual(db, u)]
        redes = []
        for r in raices:
            red = _red_ids(db, r.id)
            cel_ids = [c.id for c in db.query(Celula).filter(Celula.lider_id.in_(red), Celula.activa == True).all()]
            reps_red = [x for x in db.query(ReporteCelula).filter(
                ReporteCelula.celula_id.in_(cel_ids or [-1]),
                ReporteCelula.fecha >= lunes, ReporteCelula.fecha <= domingo).all()]
            redes.append({"lider": r, "lideres": len(red), "celulas": len(cel_ids),
                          "reportaron": len({x.celula_id for x in reps_red}),
                          "asistentes": sum(x.total_asistentes or 0 for x in reps_red),
                          "nuevos": sum(x.total_nuevos or 0 for x in reps_red)})
        datos["redes"] = redes

    if ve_finanzas:
        datos["ingresos"] = _ingresos_periodo(db, lunes, domingo)
        datos["total_ingresos"] = round(sum(datos["ingresos"].values()), 2)
        datos["egresos"] = _egresos_periodo(db, lunes, domingo)
        datos["total_egresos"] = round(sum(datos["egresos"].values()), 2)

    return templates.TemplateResponse(request, "reportes/semanal.html", ctx(
        request, d=datos, FUENTES=FUENTES_INGRESO, CATEGORIAS=CATEGORIAS_EGRESO,
    ))


# ═══════════════════════════════════════════════════════════════════════════════
# AUDITORÍA (solo admin)
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/admin/auditoria")
async def admin_auditoria(request: Request, entidad: str = "", accion: str = "", db: Session = Depends(get_db)):
    u, redir = require_admin(request)
    if redir:
        return redir
    q = db.query(AuditLog)
    if entidad:
        q = q.filter(AuditLog.entidad == entidad)
    if accion:
        q = q.filter(AuditLog.accion == accion)
    logs = q.order_by(AuditLog.fecha.desc(), AuditLog.id.desc()).limit(300).all()
    entidades = [e for (e,) in db.query(AuditLog.entidad).distinct().order_by(AuditLog.entidad).all() if e]
    acciones = [a for (a,) in db.query(AuditLog.accion).distinct().order_by(AuditLog.accion).all() if a]
    return templates.TemplateResponse(request, "admin/auditoria.html", ctx(
        request, logs=logs, entidades=entidades, acciones=acciones, entidad=entidad, accion=accion,
    ))


# ═══════════════════════════════════════════════════════════════════════════════
# CHECKLIST OPERATIVO DE CULTOS
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/cultos/{culto_id}/checklist")
async def culto_checklist_get(request: Request, culto_id: int, db: Session = Depends(get_db)):
    u, redir = require_staff(request)
    if redir:
        return redir
    culto = db.get(Culto, culto_id)
    if not culto:
        return RedirectResponse(url="/dashboard", status_code=303)
    areas = db.query(AreaServicio).filter(AreaServicio.activo == True).order_by(AreaServicio.orden).all()
    # Si no hay asignaciones aun, las creamos desde la plantilla
    if not culto.asignaciones:
        for area in areas:
            asig = AsignacionCulto(culto_id=culto_id, area_id=area.id)
            db.add(asig)
            db.flush()
            for item in area.items_plantilla:
                db.add(ChecklistItemCulto(
                    asignacion_id=asig.id,
                    descripcion=item.descripcion,
                    orden=item.orden,
                ))
        db.commit()
        db.refresh(culto)
    personas = db.query(Persona).filter(Persona.activo == True).order_by(Persona.nombre).all()
    return templates.TemplateResponse(request, "cultos/checklist.html", ctx(
        request, culto=culto, areas=areas, personas=personas,
        total_items=sum(len(a.items) for a in culto.asignaciones),
        total_done=sum(1 for a in culto.asignaciones for i in a.items if i.completado),
    ))


@app.post("/cultos/{culto_id}/checklist/asignar")
async def culto_checklist_asignar(
    request: Request, culto_id: int,
    asignacion_id: int = Form(...),
    responsable_id: str = Form(""),
    notas: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_staff(request)
    if redir:
        return redir
    asig = db.query(AsignacionCulto).filter(
        AsignacionCulto.id == asignacion_id,
        AsignacionCulto.culto_id == culto_id,
    ).first()
    if asig:
        asig.responsable_id = int(responsable_id) if responsable_id else None
        asig.notas = notas.strip()
        db.commit()
    return RedirectResponse(url=f"/cultos/{culto_id}/checklist", status_code=303)


@app.post("/api/checklist/item/{item_id}/toggle")
async def checklist_item_toggle(request: Request, item_id: int, db: Session = Depends(get_db)):
    u = check_auth(request)
    if not u:
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)
    item = db.query(ChecklistItemCulto).filter(ChecklistItemCulto.id == item_id).first()
    if item and not es_staff(u) and item.asignacion.responsable_id != u["persona_id"]:
        return JSONResponse({"ok": False, "error": "Solo el responsable del área puede marcar este ítem."}, status_code=403)
    if not item:
        return JSONResponse({"ok": False, "error": "Item no encontrado"}, status_code=404)
    persona = _persona_actual(db, u)
    item.completado = not item.completado
    item.completado_por_id = persona.id if persona and item.completado else None
    item.completado_at = ahora_lima() if item.completado else None
    # Auto-actualizar estado de la asignacion
    asig = item.asignacion
    total = len(asig.items)
    done = sum(1 for i in asig.items if i.completado)
    if done == 0:
        asig.estado = "pendiente"
    elif done == total:
        asig.estado = "completado"
    else:
        asig.estado = "en_proceso"
    db.commit()
    return JSONResponse({"ok": True, "completado": item.completado, "asignacion_estado": asig.estado,
                         "done": done, "total": total})


# ═══════════════════════════════════════════════════════════════════════════════
# COLA: ENCUENTRO -> ESCUELA
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/escuela/pendientes-matricula")
async def pendientes_matricula_get(request: Request, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    pendientes = db.query(PendienteMatricula).filter(
        PendienteMatricula.estado == "pendiente"
    ).order_by(PendienteMatricula.created_at.desc()).all()
    q = db.query(Salon).filter(Salon.activo == True)
    if not _es_admin(u):
        q = q.filter(Salon.maestro_id == u["persona_id"])
    salones = q.order_by(Salon.nivel, Salon.nombre).all()
    return templates.TemplateResponse(request, "escuela/pendientes_matricula.html", ctx(
        request, pendientes=pendientes, salones=salones,
    ))


@app.post("/escuela/pendientes-matricula/{pm_id}/matricular")
async def pendiente_matricular(
    request: Request, pm_id: int,
    salon_id: int = Form(...),
    notas: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    pm = db.get(PendienteMatricula, pm_id)
    if not pm or pm.estado != "pendiente":
        return _redir("/escuela/pendientes-matricula", error="Ese pendiente ya fue atendido.")
    salon = db.get(Salon, salon_id)
    if not salon or not salon.activo or not _puede_salon(u, salon):
        return _redir("/escuela/pendientes-matricula", error="Elige uno de tus salones activos.")
    ya = db.query(Matricula).filter(
        Matricula.persona_id == pm.persona_id,
        Matricula.estado.in_(("activo", "por_graduarse")),
    ).first()
    if ya:
        pm.estado = "matriculado"
        pm.notas = f"Ya tenía matrícula activa en {ya.salon.nombre if ya.salon else '?'}"
        db.commit()
        return _redir("/escuela/pendientes-matricula", ok="Ya tenía una matrícula activa; se quitó de la cola.")
    _crear_matricula(db, pm.persona, salon, u, motivo="Desde cola post-Encuentro")
    pm.estado = "matriculado"
    pm.notas = notas.strip()[:200]
    _audit(db, u, "matricular", "persona", pm.persona_id, f"{salon.nombre} (cola encuentro)")
    db.commit()
    return _redir("/escuela/pendientes-matricula",
                  ok=f"{pm.persona.nombre_completo} matriculado en {salon.nombre}.")


@app.post("/escuela/pendientes-matricula/{pm_id}/descartar")
async def pendiente_descartar(request: Request, pm_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    pm = db.get(PendienteMatricula, pm_id)
    if pm and pm.estado == "pendiente":
        pm.estado = "descartado"
        _audit(db, u, "descartar", "pendiente_matricula", pm.id, str(pm.persona_id))
        db.commit()
    return _redir("/escuela/pendientes-matricula", ok="Quitado de la cola.")


# ─── NOTAS POR SEMANA ──────────────────────────────────────────────────────────

CAMPOS_SEMANA = ("asistencia", "uniforme", "eva_oral", "control_libro")


@app.get("/escuela/salones/{salon_id}/notas")
async def notas_salon_get(request: Request, salon_id: int, mes: int = 1, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    salon = db.get(Salon, salon_id)
    if not _puede_salon(u, salon):
        return _redir("/escuela", error="Solo el maestro del salón (o un admin) puede ver sus notas.")
    mes = mes if 1 <= mes <= 4 else 1
    matriculas = sorted([m for m in salon.matriculas if m.estado in ("activo", "por_graduarse")],
                        key=lambda m: m.persona.nombre_completo if m.persona else "")
    notas_map = {(m.id, n.semana): n for m in matriculas for n in m.notas_semana if n.mes == mes}
    examenes_map = {m.id: e for m in matriculas for e in m.examenes_mes if e.mes == mes}
    return templates.TemplateResponse(request, "escuela/notas_salon.html", ctx(
        request, salon=salon, matriculas=matriculas,
        mes=mes, notas_map=notas_map, examenes_map=examenes_map,
    ))


@app.post("/escuela/salones/{salon_id}/notas")
async def notas_salon_post(request: Request, salon_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "maestro")
    if redir:
        return redir
    salon = db.get(Salon, salon_id)
    if not _puede_salon(u, salon):
        return _redir("/escuela", error="Solo el maestro del salón (o un admin) puede registrar notas.")
    form = await request.form()
    try:
        mes = int(form.get("mes", 1))
    except ValueError:
        mes = 1
    if not 1 <= mes <= 4:
        return _redir(f"/escuela/salones/{salon_id}/notas", error="Mes inválido.")
    mats = {m.id: m for m in salon.matriculas if m.estado in ("activo", "por_graduarse")}
    rid = _uid(u)
    invalidas = 0
    tocadas: set[int] = set()

    for key, val in form.items():
        val = str(val).strip()
        if key.startswith("nota_"):
            partes = key[5:].split("_", 2)     # {mat_id}_{semana}_{campo}
            if len(partes) != 3:
                continue
            try:
                mat_id, semana = int(partes[0]), int(partes[1])
            except ValueError:
                continue
            campo = partes[2]
            if mat_id not in mats or campo not in CAMPOS_SEMANA or not 1 <= semana <= 4:
                continue
            valor = _nota(val) if val else None
            if val and valor is None:
                invalidas += 1
                continue
            ns = db.query(NotaSemana).filter(
                NotaSemana.matricula_id == mat_id, NotaSemana.mes == mes, NotaSemana.semana == semana,
            ).first()
            if valor is not None and not ns:
                ns = NotaSemana(matricula_id=mat_id, mes=mes, semana=semana, registrado_por_id=rid)
                db.add(ns); db.flush()
            if ns:
                setattr(ns, campo, valor)
                ns.registrado_por_id = rid
                tocadas.add(mat_id)
        elif key.startswith("examen_"):
            partes = key[7:].split("_", 1)     # {mat_id}_{nota|exposicion}
            try:
                mat_id = int(partes[0])
            except ValueError:
                continue
            campo = partes[1] if len(partes) > 1 else "nota"
            if mat_id not in mats or campo not in ("nota", "exposicion"):
                continue
            if campo == "exposicion" and mes != 4:
                continue
            valor = _nota(val) if val else None
            if val and valor is None:
                invalidas += 1
                continue
            em = db.query(ExamenMes).filter(ExamenMes.matricula_id == mat_id, ExamenMes.mes == mes).first()
            if valor is not None and not em:
                em = ExamenMes(matricula_id=mat_id, mes=mes, registrado_por_id=rid)
                db.add(em); db.flush()
            if em:
                setattr(em, campo, valor)
                em.registrado_por_id = rid
                tocadas.add(mat_id)

    db.flush()
    for mid in tocadas:
        db.refresh(mats[mid])
        _sync_nota_final(db, mats[mid])
    _audit(db, u, "notas", "salon", salon_id, f"mes {mes}, {len(tocadas)} alumnos")
    db.commit()
    url = f"/escuela/salones/{salon_id}/notas?mes={mes}"
    if invalidas:
        return _redir(url, error=f"Se guardó, pero {invalidas} nota(s) fuera de 0–20 se ignoraron.")
    return _redir(url, ok="Notas guardadas.")


# ─── DEVOCIONAL ────────────────────────────────────────────────────────────────

@app.get("/escuela/salones/{salon_id}/devocional")
async def devocional_salon_get(request: Request, salon_id: int, semana: str = "", db: Session = Depends(get_db)):
    u, redir = require_roles(request, "encargado_devocional", "maestro")
    if redir:
        return redir
    salon = db.get(Salon, salon_id)
    if not _puede_salon(u, salon, devocional=True):
        return _redir("/escuela", error="No tienes acceso al devocional de ese salón.")
    matriculas = [m for m in salon.matriculas if m.estado in ("activo", "por_graduarse")]
    today = hoy_lima()
    semana_sel = (_fecha(semana) or today).isoformat()
    registros_map = {m.id: r for m in matriculas for r in m.devocionales if r.fecha.isoformat() == semana_sel}
    return templates.TemplateResponse(request, "escuela/devocional.html", ctx(
        request, salon=salon, matriculas=matriculas,
        semana=semana_sel, today=today.isoformat(),
        registros_map=registros_map,
    ))


@app.post("/escuela/salones/{salon_id}/devocional")
async def devocional_salon_post(request: Request, salon_id: int, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "encargado_devocional", "maestro")
    if redir:
        return redir
    salon = db.get(Salon, salon_id)
    if not _puede_salon(u, salon, devocional=True):
        return _redir("/escuela", error="No tienes acceso al devocional de ese salón.")
    form = await request.form()
    fecha = _fecha(str(form.get("semana", "")), hoy_lima())
    try:
        mes_num = min(max(int(form.get("mes_num", 1)), 1), 4)
        semana_num = min(max(int(form.get("semana_num", 1)), 1), 4)
    except ValueError:
        mes_num, semana_num = 1, 1
    matriculas = db.query(Matricula).filter(
        Matricula.salon_id == salon_id, Matricula.estado.in_(("activo", "por_graduarse"))
    ).all()
    for m in matriculas:
        reg = db.query(RegistroDevocional).filter(
            RegistroDevocional.matricula_id == m.id,
            RegistroDevocional.fecha == fecha,
        ).first()
        if not reg:
            reg = RegistroDevocional(matricula_id=m.id, fecha=fecha, mes=mes_num, semana=semana_num)
            db.add(reg)
        reg.trajo = form.get(f"trajo_{m.id}") == "on"
        reg.completo = form.get(f"completo_{m.id}") == "on"
        reg.mes = mes_num
        reg.semana = semana_num
        reg.registrado_por_id = _uid(u)
    db.flush()
    for m in matriculas:
        db.refresh(m)
        _sync_nota_final(db, m)
    db.commit()
    return _redir(f"/escuela/salones/{salon_id}/devocional?semana={fecha.isoformat()}", ok="Devocional guardado.")


# ─── DIEZMOS ──────────────────────────────────────────────────────────────────

@app.get("/finanzas/diezmos")
async def diezmos_get(request: Request, mes: int = 0, anio: int = 0, db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    hoy = hoy_lima()
    mes = mes if 1 <= mes <= 12 else hoy.month
    anio = anio if 2000 <= anio <= hoy.year + 1 else hoy.year
    diezmos = db.query(Diezmo).filter(Diezmo.mes == mes, Diezmo.anio == anio).order_by(Diezmo.fecha.desc()).all()
    personas = db.query(Persona).filter(Persona.activo == True).order_by(Persona.nombre).all()
    validos = [d for d in diezmos if not d.anulado]
    total = sum(d.monto for d in validos)
    diezmantes_ids = {d.persona_id for d in validos}
    no_diezmantes = [p for p in personas if p.id not in diezmantes_ids]
    return templates.TemplateResponse(request, "finanzas/diezmos.html", ctx(
        request,
        diezmos=diezmos, personas=personas,
        mes=mes, anio=anio, total=total, anio_max=hoy.year + 1,
        today=hoy.isoformat(),
        no_diezmantes=no_diezmantes,
    ))


@app.post("/finanzas/diezmos")
async def diezmos_post(
    request: Request,
    persona_id: int = Form(...),
    monto: str = Form(...),
    fecha: str = Form(""),
    observacion: str = Form(""),
    db: Session = Depends(get_db),
):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    hoy = hoy_lima()
    fecha_dt = _fecha(fecha, hoy)
    v = _monto(monto)
    if v is None or fecha_dt is None:
        return _redir("/finanzas/diezmos", error="Revisa el monto (mayor a 0) y la fecha.")
    if fecha_dt > hoy:
        return _redir("/finanzas/diezmos", error="La fecha no puede ser futura.")
    if not db.get(Persona, persona_id):
        return _redir("/finanzas/diezmos", error="Persona no encontrada.")
    d = Diezmo(
        persona_id=persona_id, monto=v, fecha=fecha_dt,
        mes=fecha_dt.month, anio=fecha_dt.year,
        notas=observacion.strip()[:300],
        registrado_por_id=_uid(u),
    )
    db.add(d); db.flush()
    _audit(db, u, "crear", "diezmo", d.id, f"S/ {v:.2f} persona {persona_id}")
    db.commit()
    return _redir(f"/finanzas/diezmos?mes={fecha_dt.month}&anio={fecha_dt.year}", ok=f"Diezmo de S/ {v:.2f} registrado.")


@app.post("/finanzas/diezmos/{diezmo_id}/anular")
async def diezmo_anular(request: Request, diezmo_id: int, motivo: str = Form(""), db: Session = Depends(get_db)):
    u, redir = require_roles(request, "tesorero")
    if redir:
        return redir
    d = db.get(Diezmo, diezmo_id)
    if not d:
        return _redir("/finanzas/diezmos", error="Registro no encontrado.")
    url = f"/finanzas/diezmos?mes={d.mes}&anio={d.anio}"
    if not motivo.strip():
        return _redir(url, error="Indica el motivo de la anulación.")
    if not d.anulado:
        d.anulado = True
        d.anulado_por_id = _uid(u)
        d.anulado_motivo = motivo.strip()[:200]
        _audit(db, u, "anular", "diezmo", d.id, f"S/ {d.monto:.2f} — {d.anulado_motivo}")
        db.commit()
    return _redir(url, ok="Diezmo anulado (queda en el historial).")
