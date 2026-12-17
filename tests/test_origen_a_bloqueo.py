"""el origen A devuelve 403/429: el cliente degrada sin reintentar ni esquivar."""
import requests

from datosdep.scraper import origen_a


class _Resp:
    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.content = b""
        self.text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class _Sesion:
    headers: dict = {}

    def __init__(self, status):
        self.status = status
        self.llamadas = 0

    def get(self, *a, **k):
        self.llamadas += 1
        return _Resp(self.status)

    post = get  # la API de actas va por POST: mismo comportamiento


def _cliente(tmp_path, status):
    c = origen_a.OrigenA()
    c.cache_dir = tmp_path
    c.sesion = _Sesion(status)
    return c


def test_acta_403_devuelve_vacia_y_no_reintenta(tmp_path, monkeypatch):
    monkeypatch.setenv("ORIGEN_A_ACTA_URL", "https://ejemplo.invalid/acta")
    monkeypatch.setattr(origen_a, "RAIZ_DATOS", tmp_path / "datos")
    c = _cliente(tmp_path, 403)
    a = c.acta(123)
    assert a.id_partido == 123
    assert c.actas_bloqueadas
    assert c.sesion.llamadas == 2  # la API (403) y, como respaldo, el PDF (403): una vez cada uno
    c.acta(124)  # circuitos abiertos: ni una petición más
    assert c.sesion.llamadas == 2
    assert not list(tmp_path.iterdir())  # los fallos no se cachean ni se guardan


def test_429_bloquea_todo_el_sitio(tmp_path):
    c = _cliente(tmp_path, 429)
    try:
        c._get("competicion.php", {"x": 1}, cachear=False)
    except origen_a.AccesoRestringido:
        pass
    assert c.sesion.llamadas == 1
    assert c.acta(1).id_partido == 1
    assert c.sesion.llamadas == 1


def test_bloqueado_sirve_el_ultimo_dato_guardado(tmp_path):
    import gzip
    import hashlib

    c = _cliente(tmp_path, 429)
    params = {"x": 1}
    clave = hashlib.sha1(f"{origen_a.BASE}/competicion.php?{sorted(params.items())}".encode()).hexdigest()
    (tmp_path / f"{clave}.html.gz").write_bytes(gzip.compress(b"<html>viejo</html>"))
    assert c._get("competicion.php", params, cachear=False) == b"<html>viejo</html>"


def test_precalentar_no_pide_si_esta_bloqueado(tmp_path, monkeypatch):
    from datosdep import precalentar

    c = _cliente(tmp_path, 429)
    monkeypatch.setattr(precalentar, "compartido", lambda: c)
    monkeypatch.setattr(precalentar, "_cola", [("acta", 1), ("acta", 2)])
    c.acta(1)  # 429 -> circuito abierto
    n = c.sesion.llamadas
    assert precalentar.paso() is None
    assert c.sesion.llamadas == n


def test_error_de_red_sirve_dato_guardado(tmp_path, monkeypatch):
    import gzip
    import hashlib

    class Caida(_Sesion):
        def get(self, *a, **k):
            raise requests.ConnectionError("sin red")

    monkeypatch.setattr(origen_a.time, "sleep", lambda s: None)
    c = _cliente(tmp_path, 200)
    c.sesion = Caida(200)
    clave = hashlib.sha1(f"{origen_a.BASE}/clasificacion.php?{sorted({'a': 1}.items())}".encode()).hexdigest()
    (tmp_path / f"{clave}.html.gz").write_bytes(gzip.compress(b"guardado"))
    assert c._get("clasificacion.php", {"a": 1}, cachear=False) == b"guardado"


def test_importar_acta_manual_json_y_html(tmp_path, monkeypatch):
    from pathlib import Path

    from datosdep import importar_acta

    monkeypatch.setattr(origen_a, "RAIZ_DATOS", tmp_path / "data")
    fx = Path(__file__).parent / "fixtures"
    c = _cliente(tmp_path / "cache", 429)
    assert importar_acta.importar(17643, fx / "acta_17643.json", cliente=c)
    assert importar_acta.importar(17644, fx / "acta_17644.html", cliente=c)
    assert c.sesion.llamadas == 0 and c.acta_en_cache(17643)
    assert not importar_acta.importar(1, fx / "acta_17643.json", esperado=(0, 0), cliente=c)
    assert not c.acta_en_cache(1)


def test_redireccion_de_una_pagina_es_web_cambiada_y_no_se_guarda_nada(tmp_path):
    """Si la web redirige a una versión nueva no se sigue (llegaría una app de JavaScript) ni se cachea."""
    c = _cliente(tmp_path, 302)
    for _ in range(3):  # ni reintentos ni peticiones nuevas durante la espera
        try:
            c._get("clasificacion.php", {"id": 1}, cachear=True)
        except origen_a.AccesoRestringido:  # la 1.ª es FuenteCambiada; las demás, "no se insiste"
            pass
    assert c.sesion.llamadas == 1
    assert c.ultimo_codigo == 302 and "ha cambiado" in c.ultimo_motivo
    assert not list(tmp_path.iterdir())  # nada en la caché
    assert c.bloqueado_ahora()


def test_web_cambiada_no_bloquea_las_actas_en_pdf(tmp_path, monkeypatch):
    monkeypatch.setenv("ORIGEN_A_ACTA_URL", "https://ejemplo.invalid/acta")
    c = _cliente(tmp_path, 302)
    try:
        c._get("previo.php", {"id_partido": 1}, cachear=True)
    except origen_a.FuenteCambiada:
        pass
    c._comprobar_bloqueo("https://ejemplo.invalid/acta")  # la zona del PDF sigue libre: no lanza
    try:
        c._comprobar_bloqueo("clasificacion.php")
        assert False, "la zona de las páginas debía seguir bloqueada"
    except origen_a.FuenteCambiada:
        pass
    except origen_a.AccesoRestringido:
        pass


class _SinRespuesta(_Sesion):
    """La web no contesta: cada petición agota su espera en un reloj simulado."""

    def __init__(self, reloj):
        self.reloj, self.llamadas = reloj, 0

    def get(self, *a, timeout, **k):
        self.llamadas += 1
        self.reloj[0] += max(timeout)
        raise requests.ReadTimeout("simulado")

    post = get


def _web_caida(tmp_path, monkeypatch):
    reloj = [100_000.0]
    monkeypatch.setattr(origen_a.time, "monotonic", lambda: reloj[0])
    monkeypatch.setattr(origen_a.time, "sleep", lambda s: reloj.__setitem__(0, reloj[0] + s))
    c = _cliente(tmp_path, 200)
    c.sesion = _SinRespuesta(reloj)
    return c, reloj


def test_web_caida_no_se_espera_en_cada_peticion(tmp_path, monkeypatch):
    import pytest

    c, reloj = _web_caida(tmp_path, monkeypatch)
    antes = reloj[0]
    for g in range(30):
        with pytest.raises(requests.RequestException):
            c.competicion(g)
    assert c.sesion.llamadas == 2 and reloj[0] - antes < 90  # solo espera la primera
    reloj[0] += 200  # pasado el rato, se vuelve a probar
    c.sesion = _Sesion(200)
    monkeypatch.setattr(c, "_pedir_api_una", lambda *a: b'{"partidos": []}')
    assert c.competicion(1).partidos == [] and not c._caidas


def test_web_caida_usa_lo_guardado_sin_esperar(tmp_path, monkeypatch):
    import gzip

    c, reloj = _web_caida(tmp_path, monkeypatch)
    for g in range(5):
        (tmp_path / f"{c._clave_api('torneo', {'id': g})}.html.gz").write_bytes(gzip.compress(b'{"partidos": []}'))
    antes = reloj[0]
    for g in range(5):
        assert c.competicion(g).partidos == []
    assert reloj[0] - antes < 90


def test_resultados_en_directo_no_dejan_al_bot_sin_atender(tmp_path, monkeypatch):
    from datosdep import directo

    c, reloj = _web_caida(tmp_path, monkeypatch)
    antes = reloj[0]
    directo.comprobar(None, {"chat_id": 1, "finales2": []}, c)
    assert reloj[0] - antes < 30


def test_resultados_en_directo_con_web_lenta_siguen_en_la_proxima(tmp_path, monkeypatch):
    from datosdep import directo
    from datosdep.models import Competicion

    c, reloj = _web_caida(tmp_path, monkeypatch)
    monkeypatch.setattr(directo, "_siguiente", 0)
    monkeypatch.setattr(directo, "_ligas", lambda: [("dh_masc", "unico", i) for i in range(9)])
    vistos = []

    def lenta(id_grupo):
        vistos.append(id_grupo)
        reloj[0] += 20
        return []

    monkeypatch.setattr(c, "clasificacion", lenta)
    monkeypatch.setattr(c, "competicion", lambda g: Competicion([], []))
    for _ in range(3):
        antes = reloj[0]
        directo.comprobar(None, {"chat_id": 1, "finales2": []}, c)
        assert reloj[0] - antes <= 60
    assert vistos == list(range(9))  # entre las tres vueltas se miran todos
