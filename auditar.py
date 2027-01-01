"""Auditoría periódica de la planilla. Corre después de cada sync.py.

Si ya toca, hace la misma conciliación que verificar.py y anota una fila en la hoja
auditoria: fecha, resultado, horas comparadas con el hub, diferencias y corregidas.
Si no toca, no hace nada.

Lo que difiere de las muestras que guarda el hub lo corrige en la planilla, y deja el
valor de antes y el de después en la hoja correcciones. Lo que no se puede comprobar
con las muestras no lo toca: el resultado es MAL, sale con código 1, la corrida queda
en rojo y GitHub manda un mail. El detalle queda en el registro de la corrida.

Cuándo toca:
  - a los 12 días de la última auditoría, antes de que el hub borre el detalle de
    las muestras (lo guarda 14 días);
  - al día siguiente, si la última dio mal.

Si el hub no responde no anota nada, y la corrida siguiente vuelve a probar.

Usa las mismas variables de entorno que sync.py.
"""

import sys
from datetime import date, datetime
from http.client import HTTPException

from gspread.utils import ValueInputOption, ValueRenderOption

from sync import (ZONA, completar_encabezado, conectar_google, fecha_texto, hoja,
                  inicio_del_dia, leer_config)
from verificar import conciliar

COLUMNAS_AUDITORIA = ['Fecha', 'Resultado', 'Horas Comparadas', 'Diferencias', 'Corregidas']
BIEN = 'OK'
MAL = 'MAL'

DIAS_ENTRE_AUDITORIAS = 12
DIAS_SI_DIO_MAL = 1
DIAS_DE_MARGEN = 2   # con más atraso que este, no poder auditar también es una alarma


def leer_auditorias(ws, hoy):
    """[(fecha, dio bien)] de la hoja. Corta si una fecha no se entiende o es futura:
    con una marca equivocada, la próxima auditoría podría no correr nunca."""
    filas = ws.get_all_values(value_render_option=ValueRenderOption.unformatted)[1:]
    auditorias = []
    for fila in filas:
        if not fila or fila[0] == '':
            continue
        try:
            fecha = date.fromisoformat(fecha_texto(fila[0]))
        except ValueError:
            sys.exit(f'Hoja auditoria: no se entiende la fecha "{fila[0]}"')
        if fecha > hoy:
            sys.exit(f'Hoja auditoria: la fecha {fecha} es futura')
        resultado = str(fila[1]).strip().upper() if len(fila) > 1 else ''
        auditorias.append((fecha, resultado == BIEN))
    return auditorias


def dias_de_atraso(auditorias, hoy):
    """Días desde que tocaba auditar; negativo si todavía no toca.
    La última es la de fecha máxima: no importa el orden de las filas. Si hay dos del
    mismo día manda la que dio bien, que es la que se agrega a mano para dar por
    cerrado un problema."""
    fecha, dio_bien = max(auditorias)
    plazo = DIAS_ENTRE_AUDITORIAS if dio_bien else DIAS_SI_DIO_MAL
    return (hoy - fecha).days - plazo


def auditar(hub_url, planilla, hoy):
    """Devuelve True si no hay nada que avisar."""
    ws = hoja(planilla, 'auditoria', COLUMNAS_AUDITORIA)
    auditorias = leer_auditorias(ws, hoy)
    atraso = dias_de_atraso(auditorias, hoy) if auditorias else 0
    if atraso < 0:
        print(f'Auditoría: todavía no toca (faltan {-atraso} días).')
        return True

    # El hub tiene que tener todas las horas desde la última auditoría que dio BIEN.
    # Desde la última a secas no sirve: después de una mala, las mismas horas
    # perdidas pasarían por viejas y la siguiente daría bien.
    buenas = [fecha for fecha, dio_bien in auditorias if dio_bien]
    exigir_desde = inicio_del_dia(max(buenas).isoformat()) if buenas else 0

    try:
        diferencias, corregidas, comparadas = conciliar(hub_url, planilla, exigir_desde,
                                                        corregir=True)
    except (OSError, HTTPException) as error:
        print(f'\nAuditoría: no se pudo hacer ({error}). No se anota; se reintenta en la próxima corrida.')
        return atraso <= DIAS_DE_MARGEN

    pendientes = diferencias - corregidas
    resultado = MAL if pendientes else BIEN
    completar_encabezado(ws, COLUMNAS_AUDITORIA)
    ws.append_rows([[hoy.isoformat(), resultado, comparadas, diferencias, corregidas]],
                   value_input_option=ValueInputOption.user_entered)
    print(f'\nAuditoría: {resultado} · horas comparadas: {comparadas} · '
          f'diferencias: {diferencias} · corregidas: {corregidas}')
    return not pendientes


def main():
    hub_url, sheet_id, credenciales = leer_config()
    planilla = conectar_google(credenciales).open_by_key(sheet_id)
    if not auditar(hub_url, planilla, datetime.now(ZONA).date()):
        sys.exit(1)


if __name__ == '__main__':
    main()
