"""Conciliación entre el hub y la planilla, en dos pasos.

Paso 1 - por_hora contra el hub: le pide al hub todo su historial (/resumen),
lo arma con las mismas funciones que usa sync.py y lo compara hora por hora
con la hoja por_hora. Informa:
  - horas que están en el hub y faltan en la planilla;
  - horas que están en la planilla y el hub ya no tiene (historial vencido);
  - horas presentes en los dos con algún valor distinto.

Paso 2 - por_dia contra por_hora: recalcula los días desde por_hora con la
misma función de sync.py y los compara con la hoja por_dia. Solo corre si el
paso 1 dio sin diferencias: si por_hora está mal, por_dia arrastra el error.

La validación de sync.py (hora con pocas muestras o con un agujero largo) se aplica
solo a las horas que tienen cant_muestras: las anteriores se asentaron sin ella.

Solo lee: no escribe nada ni en el hub ni en la planilla.
Las horas que el hub cerró después de la última sincronización no cuentan
como faltantes: las va a cargar la próxima corrida de sync.py.

Usa las mismas variables de entorno que sync.py (HUB_URL, SHEET_ID,
GOOGLE_CREDENTIALS). Sale con código 1 si encuentra diferencias.
"""

import math
import sys
from datetime import datetime

from gspread.utils import ValueRenderOption

from sync import (COLUMNAS_HORA, VALORES, ZONA, armar_horas, calcular_por_dia,
                  conectar_google, fecha_texto, leer_config, leer_muestras,
                  leer_resumen, tabla_horas)

# En la planilla los valores van con un decimal; esto solo absorbe el
# error de representación de los números con coma.
TOLERANCIA = 0.01

# Columnas que se comparan: ts identifica la hora; fecha_hora, fecha y hora
# se derivan de ts, así que no aportan nada. La última es cant_muestras.
COMPARADAS = VALORES + ['cant_muestras']
INICIO_VALORES = COLUMNAS_HORA.index(VALORES[0])


def a_numero(valor):
    """Celda vacía, None o NaN -> None; si no, float."""
    if valor is None or valor == '':
        return None
    numero = float(valor)
    if math.isnan(numero):
        return None
    return numero


def iguales(a, b):
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= TOLERANCIA


def hora_legible(ts):
    return datetime.fromtimestamp(ts, ZONA).strftime('%d/%m %H:%M')


def dia_legible(fecha):
    return datetime.strptime(fecha, '%Y-%m-%d').strftime('%d/%m')


# ---------- Paso 1: por_hora contra el hub ----------

def esperado(ts, valores, crudas, validadas):
    """Qué tendría que haber en la planilla para esa hora, según el hub.
    Devuelve None si no se puede comprobar."""
    muestras = valores[-1]
    if muestras is None:                  # asentada sin validar
        return crudas[ts]
    if validadas[ts][-1] is not None:     # validada, y el hub todavía tiene el detalle
        return validadas[ts]
    if all(v is None for v in valores[:-1]):
        return None                       # descartada, y el hub ya borró el detalle
    return crudas[ts][:-1] + [muestras]


def paso_por_hora(hub_url, planilla, exigir_desde=None):
    """Devuelve (cantidad de problemas, horas de la planilla {ts: valores},
    cantidad de horas comparadas).
    exigir_desde: una hora de la planilla con ts >= exigir_desde que no esté en el
    hub cuenta como problema: es reciente y el hub tendría que tenerla."""
    print('PASO 1 - por_hora contra el hub')

    # Hub: todo el historial, armado igual que en sync.py (con punto de rocío)
    resumen = leer_resumen(hub_url, 0)
    marcas = leer_muestras(hub_url, resumen[0][0]) if resumen else []
    hub = {f[0]: [a_numero(v) for v in f[INICIO_VALORES:]] for f in armar_horas(resumen, [])}
    validadas = {f[0]: [a_numero(v) for v in f[INICIO_VALORES:]] for f in armar_horas(resumen, marcas)}

    # Planilla: hoja por_hora, valores sin formato
    filas = planilla.worksheet('por_hora').get_all_values(
        value_render_option=ValueRenderOption.unformatted)[1:]
    hoja = {}
    repetidas = []
    for fila in filas:
        if not fila or fila[0] == '':
            continue
        ts = int(fila[0])
        if ts in hoja:
            repetidas.append(ts)
        valores = (fila + [''] * len(COLUMNAS_HORA))[INICIO_VALORES:len(COLUMNAS_HORA)]
        hoja[ts] = [a_numero(v) for v in valores]

    ultimo_sync = max(hoja, default=0)
    solo_hub = sorted(ts for ts in hub if ts not in hoja and ts <= ultimo_sync)
    pendientes = sorted(ts for ts in hub if ts > ultimo_sync)
    solo_hoja = sorted(ts for ts in hoja if ts not in hub)

    distintas = []
    sin_comprobar = 0
    for ts in sorted(set(hub) & set(hoja)):
        segun_hub = esperado(ts, hoja[ts], hub, validadas)
        if segun_hub is None:
            sin_comprobar += 1
            continue
        for nombre, h, s in zip(COMPARADAS, segun_hub, hoja[ts]):
            if not iguales(h, s):
                distintas.append((ts, nombre, h, s))

    perdidas = [ts for ts in solo_hoja if exigir_desde is not None and ts >= exigir_desde]
    solo_hoja = [ts for ts in solo_hoja if ts not in perdidas]

    comunes = len(set(hub) & set(hoja))
    print(f'Hub: {len(hub)} horas · planilla: {len(hoja)} horas · en los dos: {comunes}')
    if hub:
        print(f'Hub desde {hora_legible(min(hub))} hasta {hora_legible(max(hub))}')
    if hoja:
        print(f'Planilla desde {hora_legible(min(hoja))} hasta {hora_legible(ultimo_sync)}')
    if pendientes:
        print(f'Pendientes de sincronizar (no cuentan como error): {len(pendientes)}')

    if sin_comprobar:
        print(f'Horas descartadas sin detalle en el hub para comprobarlas: {sin_comprobar}')

    if solo_hoja:
        print(f'\nEn la planilla y no en el hub: {len(solo_hoja)} '
              f'(normal si el hub ya borró ese historial)')
        for ts in solo_hoja:
            print(f'  {hora_legible(ts)}')

    problemas = 0
    if perdidas:
        problemas += len(perdidas)
        print(f'\nHoras recientes que el hub ya no tiene: {len(perdidas)}')
        for ts in perdidas:
            print(f'  {hora_legible(ts)}')
    if repetidas:
        problemas += len(repetidas)
        print(f'\nHoras repetidas en la planilla: {len(repetidas)}')
        for ts in repetidas:
            print(f'  {hora_legible(ts)}')
    if solo_hub:
        problemas += len(solo_hub)
        print(f'\nHoras del hub que faltan en la planilla: {len(solo_hub)}')
        for ts in solo_hub:
            print(f'  {hora_legible(ts)}')
    if distintas:
        problemas += len(distintas)
        print(f'\nValores distintos: {len(distintas)}')
        for ts, nombre, h, s in distintas:
            print(f'  {hora_legible(ts)}  {nombre}: hub {h} · planilla {s}')

    return problemas, hoja, comunes - sin_comprobar


# ---------- Paso 2: por_dia contra por_hora ----------

def paso_por_dia(planilla, horas):
    """Recalcula por_dia desde las horas de la planilla y lo compara con la hoja.
    Devuelve la cantidad de problemas."""
    print('PASO 2 - por_dia recalculado desde por_hora')

    filas = [[ts] + valores[:-1] for ts, valores in sorted(horas.items())]   # sin muestras
    calculado = calcular_por_dia(tabla_horas(filas))
    columnas = [c for c in calculado.columns if c != 'fecha']
    cuentas = {}
    for fila in calculado.to_dict('records'):
        cuentas[fila['fecha']] = {c: a_numero(fila[c]) for c in columnas}

    # Hoja por_dia: se lee por nombre de columna, no por posición
    tabla = planilla.worksheet('por_dia').get_all_values(
        value_render_option=ValueRenderOption.unformatted)
    encabezado = tabla[0] if tabla else []
    faltan_columnas = [c for c in ['fecha'] + columnas if c not in encabezado]
    if faltan_columnas:
        print(f'\nA la hoja por_dia le faltan columnas: {", ".join(faltan_columnas)}')
        return len(faltan_columnas)

    hoja = {}
    for fila in tabla[1:]:
        fila = fila + [''] * (len(encabezado) - len(fila))
        datos = dict(zip(encabezado, fila))
        if datos['fecha'] == '':
            continue
        hoja[fecha_texto(datos['fecha'])] = {c: a_numero(datos[c]) for c in columnas}

    solo_cuentas = sorted(f for f in cuentas if f not in hoja)
    solo_hoja = sorted(f for f in hoja if f not in cuentas)
    distintas = []
    for fecha in sorted(set(cuentas) & set(hoja)):
        for c in columnas:
            if not iguales(cuentas[fecha][c], hoja[fecha][c]):
                distintas.append((fecha, c, cuentas[fecha][c], hoja[fecha][c]))

    print(f'Días calculados: {len(cuentas)} · en la hoja: {len(hoja)}')

    problemas = 0
    if solo_cuentas:
        problemas += len(solo_cuentas)
        print(f'\nDías que faltan en por_dia: {len(solo_cuentas)}')
        for fecha in solo_cuentas:
            print(f'  {dia_legible(fecha)}')
    if solo_hoja:
        problemas += len(solo_hoja)
        print(f'\nDías en por_dia sin horas en por_hora: {len(solo_hoja)}')
        for fecha in solo_hoja:
            print(f'  {dia_legible(fecha)}')
    if distintas:
        problemas += len(distintas)
        print(f'\nValores distintos: {len(distintas)}')
        for fecha, c, cuenta, celda in distintas:
            print(f'  {dia_legible(fecha)}  {c}: cuenta {cuenta} · planilla {celda}')
    return problemas


def conciliar(hub_url, planilla, exigir_desde=None):
    """Los dos pasos. Devuelve (cantidad de problemas, horas comparadas con el hub)."""
    problemas, horas, comparadas = paso_por_hora(hub_url, planilla, exigir_desde)
    if problemas:
        print(f'\nResultado del paso 1: {problemas} diferencia(s).')
        print('El paso 2 no se corre: con por_hora mal, por_dia arrastra el error.')
        return problemas, comparadas
    print('\nResultado del paso 1: sin diferencias. por_hora coincide con el hub.\n')

    problemas = paso_por_dia(planilla, horas)
    if problemas:
        print(f'\nResultado del paso 2: {problemas} diferencia(s).')
    else:
        print('\nResultado del paso 2: sin diferencias. por_dia coincide con las cuentas.')
    return problemas, comparadas


def main():
    hub_url, sheet_id, credenciales = leer_config()
    planilla = conectar_google(credenciales).open_by_key(sheet_id)
    problemas, _ = conciliar(hub_url, planilla)
    if problemas:
        sys.exit(1)


if __name__ == '__main__':
    main()
