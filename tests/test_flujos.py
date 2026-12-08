"""Prueba integral: BD SQLite temporal, datos de ejemplo, recorre TODAS las rutas con cada rol
y ejecuta los flujos principales (celulas, check-in, ofrendas, diezmos, egresos, encuentro,
escuela, consolidacion). Falla si alguna ruta devuelve 500 o un permiso no se respeta.

Uso:  python tests/test_flujos.py      (o con pytest, si esta instalado)
"""
import os, sys, tempfile
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(tempfile.mkdtemp(), "flujos.db")
sys.path.insert(0, RAIZ)
os.chdir(RAIZ)
os.environ["DATABASE_URL"] = "sqlite:///" + DB.replace("\\", "/")
os.environ.pop("RENDER", None)

from fastapi.testclient import TestClient
import main
from database import (SessionLocal, init_db, Persona, PersonaRol, Usuario, ProcesoEspiritual, LiderG12,
                      Celula, Salon, Culto, GrupoEncuentro, hoy_lima)
from auth import hashear_pin


def test_flujos():
    init_db()
    db = SessionLocal()

    def mk(dni, nombre, roles, etapa="visitante", sup=None, gen=None):
        p = Persona(dni=dni, nombre=nombre, apellido="Prueba", telefono="999888777")
        db.add(p); db.flush()
        db.add(ProcesoEspiritual(persona_id=p.id, etapa=etapa))
        for r in roles:
            db.add(PersonaRol(persona_id=p.id, rol=r, activo=True))
        db.add(Usuario(persona_id=p.id, pin_hash=hashear_pin("4826"), debe_cambiar_pin=False))
        if gen:
            db.add(LiderG12(persona_id=p.id, generacion=gen, supervisor_id=sup, activo=True))
        db.flush()
        return p

    admin = mk("70000001", "Ana", ["admin"])
    g1 = mk("70000002", "Luis", ["lider_g1"], "lider_celula", gen=1)
    g2 = mk("70000003", "Rosa", ["lider_g2"], "lider_celula", sup=g1.id, gen=2)
    maestro = mk("70000004", "Pedro", ["maestro"], "graduado")
    tes = mk("70000005", "Carla", ["tesorero"], "graduado")
    enc = mk("70000006", "Jorge", ["encargado_encuentro"], "graduado")
    pp = mk("70000007", "Elena", ["encargado_pre_post"], "graduado")
    dev = mk("70000008", "Marta", ["encargado_devocional"], "graduado")
    miembro = mk("70000009", "Juan", [], "visitante")
    cel = Celula(nombre_casa="Casa Luz", lider_id=g2.id, activa=True); db.add(cel)
    cel_otra = Celula(nombre_casa="Casa Ajena", lider_id=admin.id, activa=True); db.add(cel_otra)
    salon = Salon(nivel=1, nombre="N1 Noche", turno="noche", anio=2026, maestro_id=maestro.id, activo=True); db.add(salon)
    culto = Culto(tipo="domingo", fecha=hoy_lima()); db.add(culto)
    grupo = GrupoEncuentro(nombre="Encuentro Dic", costo=150); db.add(grupo)
    db.commit()
    IDS = dict(cel=cel.id, cel_otra=cel_otra.id, salon=salon.id, culto=culto.id, grupo=grupo.id,
               miembro=miembro.id, g2=g2.id, admin=admin.id)
    db.close()

    fallos = []

    def chk(c, metodo, url, quien, esperado=None, **kw):
        r = getattr(c, metodo)(url, follow_redirects=False, **kw)
        ok = r.status_code < 500 and (esperado is None or r.status_code in esperado)
        if not ok:
            fallos.append(f"{quien} {metodo.upper()} {url} -> {r.status_code} {r.headers.get('location','')} {r.text[:300]!r}")
        return r

    def cliente(dni):
        c = TestClient(main.app, base_url="http://testserver")
        c.headers.update({"origin": "http://testserver"})
        r = c.post("/login", data={"dni": dni, "pin": "4826"}, follow_redirects=False)
        assert r.status_code == 303, (dni, r.status_code, r.text[:200])
        return c

    GETS = ["/dashboard", "/personas", "/personas?rol=maestro", f"/personas/{IDS['miembro']}", "/personas/nueva",
            "/celulas", "/celulas/formulario", "/liderazgo/reuniones", "/ofrendas", f"/ofrendas/{IDS['culto']}",
            "/encuentro", f"/encuentro/{IDS['grupo']}", f"/cultos/{IDS['culto']}/asistencia",
            f"/cultos/{IDS['culto']}/checklist", "/g12", "/api/g12/arbol", "/agenda", "/agenda?mes=1&anio=2026",
            "/escuela", f"/escuela/salones/{IDS['salon']}", "/escuela/pendientes-matricula",
            f"/escuela/salones/{IDS['salon']}/notas?mes=2", f"/escuela/salones/{IDS['salon']}/devocional",
            "/mis-notas", "/mi-perfil", "/consolidacion", "/consolidacion?filtro=sin_contacto",
            "/reportes/semanal", "/finanzas/diezmos", "/finanzas/egresos", "/finanzas/cierre", "/admin/auditoria",
            "/export/personas", "/export/celulas", "/export/ofrendas", "/export/diezmos", "/export/encuentro",
            f"/export/notas/{IDS['salon']}", "/export/escuela", "/export/cierre", "/cambiar-pin",
            "/api/personas/dni/70000003"]

    usuarios = {"admin": "70000001", "g1": "70000002", "g2": "70000003", "maestro": "70000004",
                "tesorero": "70000005", "encuentro": "70000006", "prepost": "70000007",
                "devocional": "70000008", "miembro": "70000009"}

    clientes = {k: cliente(v) for k, v in usuarios.items()}
    for quien, c in clientes.items():
        for g in GETS:
            chk(c, "get", g, quien)

    A, T, L2, M, E = clientes["admin"], clientes["tesorero"], clientes["g2"], clientes["maestro"], clientes["encuentro"]

    # ─── Flujos de escritura ────────────────────────────────────────────────────
    chk(A, "post", "/celulas/nueva", "admin", {303}, data={"nombre_casa": "Casa Nueva", "emoji": "🏡", "lider_id": IDS["g2"]})
    chk(L2, "post", "/celulas/nueva", "g2", {303}, data={"nombre_casa": "Casa Ilegal", "lider_id": IDS["admin"]})
    chk(L2, "post", f"/celulas/{IDS['cel_otra']}/toggle", "g2", {303})
    r = chk(L2, "get", "/api/personas/dni/70000003", "g2", {200})
    assert r.json()["celulas_lider"], r.json()
    rep = {"lider_dni": "70000003", "celula_id": IDS["cel"], "fecha_reunion": hoy_lima().isoformat(), "tema": "<script>x</script>",
           "ofrenda": "12.5", "asistentes": [{"nombre": "Visita Uno", "dni": "71111111", "tipo": "nuevo"},
                                             {"nombre": "Sin DNI", "tipo": "regular"}]}
    r = chk(L2, "post", "/api/celulas/reporte", "g2", {200}, json=rep); assert r.json()["ok"], r.json()
    r = chk(L2, "post", "/api/celulas/reporte", "g2", {400}, json={**rep, "celula_id": IDS["cel_otra"]})
    r = TestClient(main.app).post("/api/celulas/reporte", json=rep, follow_redirects=False)
    assert r.status_code in (303, 401), ("anon reporte", r.status_code)
    r = TestClient(main.app).get("/api/personas/dni/70000003", follow_redirects=False)
    assert r.status_code in (303, 401), ("anon dni", r.status_code)

    # check-in líderes (JSON)
    r = chk(L2, "post", "/liderazgo/reuniones", "g2", {303}, data={"descripcion": "Reunión"})
    rid = r.headers["location"].rsplit("/", 1)[-1]
    r = chk(L2, "post", f"/liderazgo/checkin/{rid}", "g2", {200}, json={"dni": "70000002"}); assert r.json()["ok"], r.json()
    chk(L2, "get", f"/liderazgo/checkin/{rid}", "g2", {200})

    # culto asistencia
    r = chk(L2, "post", f"/cultos/{IDS['culto']}/asistencia", "g2", {200}, json={"dni": "70000009"}); assert r.json()["ok"]
    r = chk(L2, "post", f"/cultos/{IDS['culto']}/asistencia", "g2", {200}, json={"nombre": "Visita <b>X</b>"}); assert r.json()["tipo"] == "visitante"
    chk(clientes["miembro"], "post", f"/cultos/{IDS['culto']}/asistencia", "miembro", {403}, json={"dni": "70000009"})

    # ofrendas
    chk(T, "post", f"/ofrendas/{IDS['culto']}/registrar", "tes", {303}, data={"monto": "-5"})
    chk(T, "post", f"/ofrendas/{IDS['culto']}/registrar", "tes", {303}, data={"monto": "nan"})
    chk(T, "post", f"/ofrendas/{IDS['culto']}/registrar", "tes", {303}, data={"monto": "150.50", "concepto": "ofrenda"})
    chk(T, "post", "/ofrendas/registro/1/anular", "tes", {303}, data={"motivo": "duplicado"})
    chk(T, "post", "/ofrendas/siembra", "tes", {303}, data={"fecha": hoy_lima().isoformat(), "monto": "30"})
    chk(T, "post", "/ofrendas/culto", "tes", {303}, data={"tipo": "domingo", "fecha": hoy_lima().isoformat()})

    # diezmos / egresos
    chk(T, "post", "/finanzas/diezmos", "tes", {303}, data={"persona_id": IDS["miembro"], "monto": "100", "fecha": hoy_lima().isoformat()})
    chk(T, "post", "/finanzas/diezmos/1/anular", "tes", {303}, data={"motivo": "error"})
    chk(T, "post", "/finanzas/diezmos", "tes", {303}, data={"persona_id": IDS["miembro"], "monto": "80"})
    chk(T, "post", "/finanzas/egresos", "tes", {303}, data={"monto": "45", "categoria": "servicios", "descripcion": "Luz"})
    chk(T, "post", "/finanzas/egresos/1/anular", "tes", {303}, data={"motivo": "x"})
    chk(T, "get", "/finanzas/cierre", "tes", {200})
    chk(clientes["miembro"], "get", "/finanzas/egresos", "miembro", {303})

    # encuentro
    chk(E, "post", "/encuentro/nuevo", "enc", {303}, data={"nombre": "Encuentro Feb", "costo": "120"})
    chk(E, "post", f"/encuentro/{IDS['grupo']}/inscribir", "enc", {303}, data={"dni": "70000009", "talla_polo": "M"})
    chk(E, "post", "/encuentro/inscripciones/1/pago", "enc", {303}, data={"monto": "50", "metodo": "yape"})
    chk(E, "post", "/encuentro/inscripciones/1/pago", "enc", {303}, data={"monto": "abc"})
    chk(E, "post", "/encuentro/pagos/1/anular", "enc", {303}, data={"motivo": "error"})
    chk(E, "post", f"/encuentro/{IDS['grupo']}/estado", "enc", {303}, data={"estado": "hackeado"})
    chk(E, "post", f"/encuentro/{IDS['grupo']}/editar", "enc", {303}, data={"nombre": "Encuentro Dic", "costo": "160"})
    chk(E, "post", "/encuentro/inscripciones/1/completar", "enc", {303})
    chk(E, "get", f"/encuentro/{IDS['grupo']}", "enc", {200})
    chk(clientes["prepost"], "get", f"/encuentro/{IDS['grupo']}", "prepost", {200})

    # escuela: cola -> matricula -> notas -> devocional
    chk(M, "get", "/escuela/pendientes-matricula", "maestro", {200})
    chk(M, "post", "/escuela/pendientes-matricula/1/matricular", "maestro", {303}, data={"salon_id": IDS["salon"]})
    notas = {"mes": "1", "nota_1_1_asistencia": "20", "nota_1_1_uniforme": "18", "nota_1_2_eva_oral": "25",
             "examen_1_nota": "15", "nota_999_1_asistencia": "20"}
    chk(M, "post", f"/escuela/salones/{IDS['salon']}/notas", "maestro", {303}, data=notas)
    chk(clientes["devocional"], "post", f"/escuela/salones/{IDS['salon']}/devocional", "dev", {303},
        data={"semana": hoy_lima().isoformat(), "mes_num": "1", "semana_num": "1", "trajo_1": "on", "completo_1": "on"})
    chk(clientes["devocional"], "post", f"/escuela/salones/{IDS['salon']}/notas", "dev", {303}, data=notas)
    chk(M, "get", "/escuela/matriculas/1", "maestro", {200})
    chk(M, "post", "/escuela/matriculas/1/nota", "maestro", {303}, data={"trabajo_final": "17"})
    chk(T, "post", "/escuela/matriculas/1/abono", "tes", {303}, data={"monto": "30", "metodo": "efectivo"})
    chk(M, "post", "/escuela/matriculas/1/estado", "maestro", {303}, data={"estado": "graduado"})
    chk(M, "get", "/escuela/matriculas/1/certificado", "maestro", {200})
    chk(clientes["miembro"], "get", "/escuela/matriculas/1/certificado", "miembro", {200})
    chk(clientes["miembro"], "get", "/mis-notas", "miembro", {200})

    # consolidación / mi perfil
    chk(clientes["miembro"], "post", "/mi-perfil/pedido", "miembro", {303}, data={"tipo": "oracion", "detalle": "Por mi salud"})
    chk(clientes["miembro"], "post", "/mi-perfil", "miembro", {303}, data={"telefono": "987654321", "talla_polo": "L"})
    chk(clientes["prepost"], "get", "/consolidacion", "prepost", {200})
    chk(clientes["prepost"], "post", f"/consolidacion/{IDS['miembro']}/seguimiento", "prepost", {303},
        data={"tipo": "llamada", "resultado": "contactado", "notas": "ok", "volver": "//evil.com"})
    chk(clientes["prepost"], "post", "/consolidacion/pedidos/1/atender", "prepost", {303})

    # agenda
    chk(clientes["miembro"], "post", "/agenda/nuevo", "miembro", {303}, data={"titulo": "x", "fecha_inicio": "2026-12-20"})
    chk(L2, "post", "/agenda/nuevo", "g2", {303}, data={"titulo": "Vigilia", "fecha_inicio": "2026-12-20", "tipo": "culto"})

    # CSRF
    r = TestClient(main.app).post("/login", data={"dni": "1", "pin": "1"}, headers={"origin": "http://evil.com"}, follow_redirects=False)
    assert r.status_code == 403, ("csrf", r.status_code)

    # Vuelve a recorrer todo con datos ya cargados
    for quien, c in clientes.items():
        for g in GETS + ["/escuela/matriculas/1", f"/liderazgo/checkin/{rid}"]:
            chk(c, "get", g, quien)

    print("\n".join(fallos) if fallos else "SIN FALLOS")
    assert not fallos, f"{len(fallos)} fallos"


if __name__ == "__main__":
    test_flujos()
