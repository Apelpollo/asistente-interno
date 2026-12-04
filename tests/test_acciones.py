"""Reglas de las acciones: se prueban sin base de datos."""
import pytest

from app import acciones
from app.acciones import AccionInvalida, validar_propuesta, validar_transicion


@pytest.mark.parametrize("actual,nuevo", [
    ("planeada", "en_proceso"),
    ("en_proceso", "retenida"),
    ("en_proceso", "terminada"),
    ("retenida", "en_proceso"),
])
def test_transiciones_permitidas(actual, nuevo):
    validar_transicion(actual, nuevo)  # no lanza


@pytest.mark.parametrize("actual,nuevo", [
    ("retenida", "terminada"),   # una orden retenida no se puede dar por terminada (PR-07)
    ("terminada", "en_proceso"),  # terminada es final
    ("planeada", "terminada"),
    ("retenida", "retenida"),
])
def test_transiciones_prohibidas(actual, nuevo):
    with pytest.raises(AccionInvalida):
        validar_transicion(actual, nuevo)


@pytest.mark.parametrize("orden_id,estado,motivo", [
    (0, "retenida", "defecto crítico en inspección"),     # id inválido
    (-3, "retenida", "defecto crítico en inspección"),
    (2, "borrada", "defecto crítico en inspección"),      # estado inventado por el modelo
    (2, "retenida", "porque sí"),                         # motivo demasiado corto
    ("dos", "retenida", "defecto crítico en inspección"),  # tipo incorrecto
])
def test_salida_del_modelo_invalida(orden_id, estado, motivo):
    with pytest.raises(AccionInvalida):
        validar_propuesta(orden_id, estado, motivo)


def test_propuesta_valida_normaliza():
    p = validar_propuesta("2", "retenida", "  Defecto crítico en la inspección del lote  ")
    assert p.orden_id == 2 and p.motivo.startswith("Defecto")


def test_proponer_valida_contra_estado_real(monkeypatch):
    """El estado actual sale de la base, no de lo que diga el modelo: retenida -> terminada se rechaza
    antes de abrir la conexión de escritura."""
    monkeypatch.setattr(acciones, "_estado_actual", lambda orden_id: "retenida")
    monkeypatch.setattr(acciones.db, "get_actions_connection",
                        lambda: pytest.fail("no debió intentar escribir"))
    with pytest.raises(AccionInvalida, match="retenida"):
        acciones.proponer(4, "terminada", "ya se puede enviar al cliente")
