import bcrypt
import time
from datetime import datetime
from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from database import Persona, Usuario


def hashear_pin(pin: str) -> str:
    return bcrypt.hashpw(pin.encode(), bcrypt.gensalt()).decode()


def verificar_pin(pin: str, pin_hash: str) -> bool:
    try:
        return bcrypt.checkpw(pin.encode(), pin_hash.encode())
    except Exception:
        return False


def pin_inicial(dni: str) -> str:
    """Primeros 4 dígitos del DNI."""
    digits = "".join(c for c in dni if c.isdigit())
    return digits[:4] if len(digits) >= 4 else digits.ljust(4, "0")


def pin_valido_nuevo(pin: str, dni: str) -> str | None:
    """Devuelve un mensaje de error, o None si el PIN nuevo es aceptable."""
    if not pin.isdigit() or not (4 <= len(pin) <= 8):
        return "El PIN debe tener entre 4 y 8 números."
    if pin == pin_inicial(dni):
        return "El PIN nuevo no puede ser igual a los primeros 4 números de tu DNI."
    if len(set(pin)) == 1 or pin in "0123456789" or pin in "9876543210":
        return "Elige un PIN menos obvio (no repitas ni sigas números en orden)."
    return None


# ── Bloqueo por intentos fallidos (en memoria; Render corre una sola instancia) ──
MAX_INTENTOS = 5
BLOQUEO_SEG = 15 * 60
_intentos: dict[str, list[float]] = {}


def _clave_intento(dni: str, ip: str) -> list[str]:
    return [f"dni:{dni}", f"ip:{ip}"]


def login_bloqueado(dni: str, ip: str) -> int:
    """Segundos restantes de bloqueo (0 si puede intentar)."""
    ahora = time.time()
    restante = 0
    for k in _clave_intento(dni, ip):
        fallos = [t for t in _intentos.get(k, []) if ahora - t < BLOQUEO_SEG]
        _intentos[k] = fallos
        limite = MAX_INTENTOS if k.startswith("dni:") else MAX_INTENTOS * 4
        if len(fallos) >= limite:
            restante = max(restante, int(BLOQUEO_SEG - (ahora - fallos[0])))
    return restante


def registrar_fallo(dni: str, ip: str):
    for k in _clave_intento(dni, ip):
        _intentos.setdefault(k, []).append(time.time())


def limpiar_fallos(dni: str):
    _intentos.pop(f"dni:{dni}", None)


ROLES_STAFF = {"admin", "maestro", "lider_g1", "lider_g2", "tesorero",
               "encargado_encuentro", "encargado_pre_post", "encargado_devocional"}


def get_session_user(request: Request) -> dict | None:
    return request.session.get("usuario")


def login_session(request: Request, persona: Persona, usuario: Usuario, db: Session):
    usuario.ultimo_acceso = datetime.utcnow()
    db.commit()
    request.session["usuario"] = {
        "persona_id": persona.id,
        "dni": persona.dni,
        "nombre": persona.nombre_completo,
        "roles": persona.lista_roles(),
        "debe_cambiar_pin": usuario.debe_cambiar_pin,
        "refrescado": time.time(),
    }


def logout_session(request: Request):
    request.session.clear()


def redirect_login():
    return RedirectResponse(url="/login", status_code=303)


def check_auth(request: Request):
    """Devuelve el usuario de sesión o None."""
    return get_session_user(request)


def require_admin(request: Request):
    u = get_session_user(request)
    if not u:
        return None, redirect_login()
    if "admin" not in u["roles"]:
        return None, RedirectResponse(url="/dashboard", status_code=303)
    return u, None


def require_roles(request: Request, *roles):
    """Permite acceso si tiene cualquiera de los roles dados (o es admin)."""
    u = get_session_user(request)
    if not u:
        return None, redirect_login()
    allowed = set(roles) | {"admin"}
    if not any(r in allowed for r in u["roles"]):
        return None, RedirectResponse(url="/dashboard?error=No+tienes+acceso+a+esa+sección", status_code=303)
    return u, None


def require_staff(request: Request):
    """Cualquier usuario con un rol de servicio (no solo miembro)."""
    return require_roles(request, *ROLES_STAFF)


def es_staff(u: dict | None) -> bool:
    return bool(u) and any(r in ROLES_STAFF for r in u.get("roles", []))
