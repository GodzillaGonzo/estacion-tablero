"""Conciliación entre el hub y la planilla: compara hora por hora.

Le pide al hub todo su historial (/resumen), lo arma con las mismas funciones
que usa sync.py y lo compara con la hoja por_hora de la planilla. Informa:
  - horas que están en el hub y faltan en la planilla;
  - horas que están en la planilla y el hub ya no tiene (historial vencido);
  - horas presentes en los dos con algún valor distinto.

Solo lee: no escribe nada ni en el hub ni en la planilla.
Las horas que el hub cerró después de la última sincronización no cuentan
como faltantes: las va a cargar la próxima corrida de sync.py.

Usa las mismas variables de entorno que sync.py (HUB_URL, SHEET_ID,
GOOGLE_CREDENTIALS). Sale con código 1 si encuentra diferencias.
"""

import sys
from datetime import datetime

from gspread.utils import ValueRenderOption

from sync import (COLUMNAS_HORA, ZONA, conectar_google, fila_hora,
                  leer_config, leer_resumen)

# En la planilla los valores van con un decimal; esto solo absorbe el
# error de representación de los números con coma.
TOLERANCIA = 0.01

# Columnas que se comparan: ts identifica la hora; fecha_hora, fecha y hora
# se derivan de ts, así que no aportan nada.
VALORES = COLUMNAS_HORA[4:]
INICIO_VALORES = COLUMNAS_HORA.index(VALORES[0])


def a_numero(valor):
    """Celda vacía o None -> None; si no, float."""
    if valor is None or valor == '':
        return None
    return float(valor)


def iguales(a, b):
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= TOLERANCIA


def hora_legible(ts):
    return datetime.fromtimestamp(ts, ZONA).strftime('%d/%m %H:%M')


def main():
    hub_url, sheet_id, credenciales = leer_config()

    # Hub: todo el historial, armado igual que en sync.py (con punto de rocío)
    hub = {}
    for fila in leer_resumen(hub_url, 0):
        completa = fila_hora(*fila)
        hub[completa[0]] = [a_numero(v) for v in completa[INICIO_VALORES:]]

    # Planilla: hoja por_hora, valores sin formato
    planilla = conectar_google(credenciales).open_by_key(sheet_id)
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

    # ---------- Informe ----------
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

    if problemas:
        print(f'\nResultado: {problemas} diferencia(s).')
        sys.exit(1)
    print('\nResultado: sin diferencias. La planilla coincide con el hub.')


if __name__ == '__main__':
    main()
