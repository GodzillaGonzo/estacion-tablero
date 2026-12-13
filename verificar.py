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

Solo lee: no escribe nada ni en el hub ni en la planilla.
Las horas que el hub cerró después de la última sincronización no cuentan
como faltantes: las va a cargar la próxima corrida de sync.py.

Usa las mismas variables de entorno que sync.py (HUB_URL, SHEET_ID,
GOOGLE_CREDENTIALS). Sale con código 1 si encuentra diferencias.
"""

import math
import sys
from datetime import date, datetime, timedelta

from gspread.utils import ValueRenderOption

from sync import (COLUMNAS_HORA, ZONA, calcular_por_dia, conectar_google,
                  fila_hora, leer_config, leer_resumen, tabla_horas)

# En la planilla los valores van con un decimal; esto solo absorbe el
# error de representación de los números con coma.
TOLERANCIA = 0.01

# Columnas que se comparan: ts identifica la hora; fecha_hora, fecha y hora
# se derivan de ts, así que no aportan nada.
VALORES = COLUMNAS_HORA[4:]
INICIO_VALORES = COLUMNAS_HORA.index(VALORES[0])

# Sheets guarda las fechas como días desde el 30/12/1899
ORIGEN_SHEETS = date(1899, 12, 30)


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


def fecha_texto(valor):
    """Fecha de por_dia: número de serie de Sheets o texto -> 'AAAA-MM-DD'."""
    if isinstance(valor, (int, float)):
        return (ORIGEN_SHEETS + timedelta(days=int(valor))).isoformat()
    return str(valor)


def dia_legible(fecha):
    return datetime.strptime(fecha, '%Y-%m-%d').strftime('%d/%m')


# ---------- Paso 1: por_hora contra el hub ----------

def paso_por_hora(hub_url, planilla):
    """Devuelve (cantidad de problemas, horas de la planilla {ts: valores})."""
    print('PASO 1 - por_hora contra el hub')

    # Hub: todo el historial, armado igual que en sync.py (con punto de rocío)
    hub = {}
    for fila in leer_resumen(hub_url, 0):
        completa = fila_hora(*fila)
        hub[completa[0]] = [a_numero(v) for v in completa[INICIO_VALORES:]]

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
    for ts in sorted(set(hub) & set(hoja)):
        for nombre, h, s in zip(VALORES, hub[ts], hoja[ts]):
            if not iguales(h, s):
                distintas.append((ts, nombre, h, s))

    comunes = len(set(hub) & set(hoja))
    print(f'Hub: {len(hub)} horas · planilla: {len(hoja)} horas · en los dos: {comunes}')
    if hub:
        print(f'Hub desde {hora_legible(min(hub))} hasta {hora_legible(max(hub))}')
    if hoja:
        print(f'Planilla desde {hora_legible(min(hoja))} hasta {hora_legible(ultimo_sync)}')
    if pendientes:
        print(f'Pendientes de sincronizar (no cuentan como error): {len(pendientes)}')

    if solo_hoja:
        print(f'\nEn la planilla y no en el hub: {len(solo_hoja)} '
              f'(normal si el hub ya borró ese historial)')
        for ts in solo_hoja:
            print(f'  {hora_legible(ts)}')

    problemas = 0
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

    return problemas, hoja


# ---------- Paso 2: por_dia contra por_hora ----------

def paso_por_dia(planilla, horas):
    """Recalcula por_dia desde las horas de la planilla y lo compara con la hoja.
    Devuelve la cantidad de problemas."""
    print('PASO 2 - por_dia recalculado desde por_hora')

    filas = [[ts] + valores for ts, valores in sorted(horas.items())]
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


def main():
    hub_url, sheet_id, credenciales = leer_config()
    planilla = conectar_google(credenciales).open_by_key(sheet_id)

    problemas, horas = paso_por_hora(hub_url, planilla)
    if problemas:
        print(f'\nResultado del paso 1: {problemas} diferencia(s).')
        print('El paso 2 no se corre: con por_hora mal, por_dia arrastra el error.')
        sys.exit(1)
    print('\nResultado del paso 1: sin diferencias. por_hora coincide con el hub.\n')

    problemas = paso_por_dia(planilla, horas)
    if problemas:
        print(f'\nResultado del paso 2: {problemas} diferencia(s).')
        sys.exit(1)
    print('\nResultado del paso 2: sin diferencias. por_dia coincide con las cuentas.')


if __name__ == '__main__':
    main()
