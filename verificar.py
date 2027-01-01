"""Conciliación entre el hub y la planilla, en dos pasos.

Paso 1 - por_hora contra el hub: le pide al hub las muestras cada 30 s, rehace con
ellas cada hora con las mismas funciones que usa sync.py (sin las atípicas) y la
compara con la hoja por_hora. Las horas más viejas, sin muestras en el hub, se
comparan con su resumen por hora. Informa:
  - horas que están en el hub y faltan en la planilla;
  - horas que están en la planilla y el hub ya no tiene (historial vencido);
  - horas presentes en los dos con algún valor distinto.

Paso 2 - por_dia contra por_hora: recalcula los días desde por_hora con la
misma función de sync.py y los compara con la hoja por_dia. Solo corre si el
paso 1 dio sin diferencias: si por_hora está mal, por_dia arrastra el error.

La validación de sync.py (hora con pocas muestras o con un agujero largo) se aplica
solo a las horas que tienen cant_muestras: las anteriores se asentaron sin ella.

Corrido así, solo lee: no escribe nada ni en el hub ni en la planilla. auditar.py usa
esta misma conciliación con corregir=True: lo que difiere de las muestras del hub se
reescribe en la planilla, la fila que falta se repone, y todo queda anotado en la hoja
correcciones.
Las horas que el hub cerró después de la última sincronización no cuentan
como faltantes: las va a cargar la próxima corrida de sync.py.

Usa las mismas variables de entorno que sync.py (HUB_URL, SHEET_ID,
GOOGLE_CREDENTIALS). Sale con código 1 si encuentra diferencias.
"""

import math
import sys
from datetime import datetime

from gspread.utils import ValueRenderOption

from sync import (COLUMNAS_HORA, HORA_S, VALORES, ZONA, agregar_horas,
                  anotar_correcciones, armar_horas,
                  calcular_por_dia, conectar_google, escribir_dias, escribir_horas,
                  fecha_texto, inicio_del_dia, leer_config, leer_muestras,
                  leer_resumen, tabla_horas)

# En la planilla los valores van con un decimal; esto solo absorbe el
# error de representación de los números con coma.
TOLERANCIA = 0.01

# Columnas que se comparan: ts identifica la hora; fecha_hora, fecha y hora
# se derivan de ts, así que no aportan nada. La última es cant_muestras.
COMPARADAS = VALORES + ['cant_muestras']
INICIO_VALORES = COLUMNAS_HORA.index(VALORES[0])

# Si difiere más que esta parte de lo comparado, no es una celda tocada: algo grande
# anda mal (un hub nuevo, un error del programa) y corregir solo lo empeoraría.
CORREGIR_HASTA = 0.10


def a_numero(valor):
    """Celda vacía, None, NaN o un texto escrito por error -> None; si no, float."""
    if valor is None or valor == '':
        return None
    try:
        numero = float(valor)
    except ValueError:
        return None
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

def separar(fila):
    """Fila de por_hora -> (COMPARADAS como números, marca de corrección)."""
    *numeros, marca = (list(fila) + [''] * len(COLUMNAS_HORA))[INICIO_VALORES:len(COLUMNAS_HORA)]
    return [a_numero(v) for v in numeros], marca or None


def esperado(ts, fila, hub):
    """Qué tendría que haber en la planilla para esa hora, según el hub.
    Devuelve (valores, marca, se puede corregir). valores es None si no se puede
    comprobar. Solo se corrige con las muestras en la mano."""
    valores, marca = fila
    cruda, _ = hub['resumen'][ts]
    if valores[-1] is None:                       # asentada sin validar
        return cruda, None, False
    if ts in hub['muestras'] and ts - HORA_S >= hub['desde']:
        rehecha, marca_rehecha = hub['muestras'][ts]
        sin_filtrar = hub['sin_filtrar'][ts][0]
        confiable = (
            # el hub conserva todas las muestras que se usaron
            sin_filtrar[-1] >= valores[-1]
            # las muestras y el resumen del hub cuentan lo mismo
            and (sin_filtrar[0] is None
                 or all(iguales(a, b) for a, b in zip(sin_filtrar[:-1], cruda)))
            # no se vuelve a meter un error que ya se había sacado
            and not (marca and not marca_rehecha))
        return rehecha, marca_rehecha, confiable
    if marca or all(v is None for v in valores[:-1]):
        return None, None, False                  # corregida o sin dato, y ya no hay muestras
    return cruda[:-1] + [valores[-1]], None, False


def paso_por_hora(hub_url, planilla, exigir_desde=None, corregir=False):
    """Devuelve (cantidad de problemas, cuántos se corrigieron, horas de la planilla
    {ts: valores}, cantidad de horas comparadas).
    exigir_desde: una hora de la planilla con ts >= exigir_desde que no esté en el
    hub cuenta como problema: es reciente y el hub tendría que tenerla."""
    print('PASO 1 - por_hora contra el hub')

    # Planilla: hoja por_hora, valores sin formato
    ws = planilla.worksheet('por_hora')
    filas = ws.get_all_values(value_render_option=ValueRenderOption.unformatted)[1:]
    hoja = {}
    numero_fila = {}
    repetidas = []
    for n, fila in enumerate(filas, start=2):
        if not fila or fila[0] == '':
            continue
        ts = int(fila[0])
        if ts in hoja:
            repetidas.append(ts)
        hoja[ts] = separar(fila)
        numero_fila[ts] = n

    ultimo_sync = max(hoja, default=0)

    # Hub: el resumen de todo el historial y las horas rehechas desde las muestras.
    # Las atípicas se buscan hasta el último día cerrado, igual que en sync.py.
    resumen = leer_resumen(hub_url, 0)
    muestras = leer_muestras(hub_url, resumen[0][0]) if resumen else []
    hoy = inicio_del_dia(datetime.fromtimestamp(ultimo_sync, ZONA).strftime('%Y-%m-%d'))

    def segun(muestras_usadas):
        return {f[0]: separar(f) for f in armar_horas(resumen, muestras_usadas)}

    hub = segun([])
    con_muestras = {m[0] - m[0] % HORA_S for m in muestras}
    rehechas = {f[0]: f for f in armar_horas(resumen, muestras, hoy) if f[0] in con_muestras}
    datos_hub = {
        'resumen': hub,
        'muestras': {ts: separar(f) for ts, f in rehechas.items()},
        'sin_filtrar': segun(muestras),
        'desde': min(con_muestras, default=0),   # a esta le falta la hora anterior
    }
    solo_hub = sorted(ts for ts in hub if ts not in hoja and ts <= ultimo_sync)
    pendientes = sorted(ts for ts in hub if ts > ultimo_sync)
    solo_hoja = sorted(ts for ts in hoja if ts not in hub)

    distintas = []
    a_corregir = {}
    sin_comprobar = 0
    for ts in sorted(set(hub) & set(hoja)):
        segun_hub, marca, corregible = esperado(ts, hoja[ts], datos_hub)
        if segun_hub is None:
            sin_comprobar += 1
            continue
        difieren = [(ts, nombre, h, s) for nombre, h, s in zip(COMPARADAS, segun_hub, hoja[ts][0])
                    if not iguales(h, s)]
        if marca != hoja[ts][1]:
            difieren.append((ts, 'correccion', marca, hoja[ts][1]))
        distintas += difieren
        if difieren and corregible and ts not in repetidas:
            a_corregir[ts] = (segun_hub, marca)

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

    # Filas que faltan (alguien las borró): se reponen si el hub tiene sus muestras y
    # coinciden con su resumen. La primera hora del detalle no: le falta la anterior.
    a_reponer = [ts for ts in solo_hub
                 if ts in rehechas and ts - HORA_S >= datos_hub['desde']
                 and (datos_hub['sin_filtrar'][ts][0][0] is None
                      or all(iguales(a, b) for a, b in zip(datos_hub['sin_filtrar'][ts][0][:-1],
                                                           hub[ts][0])))]

    comparadas = comunes - sin_comprobar
    corregidos = 0
    if corregir and (a_corregir or a_reponer):
        cuantas = len(a_corregir) + len(a_reponer)
        if cuantas > max(1, CORREGIR_HASTA * comparadas):
            print(f'\nDifieren {cuantas} horas: son demasiadas, no se corrige ninguna.')
        else:
            cambios = [('por_hora', datetime.fromtimestamp(ts, ZONA).strftime('%Y-%m-%d %H:%M'),
                        nombre, s, h) for ts, nombre, h, s in distintas if ts in a_corregir]
            cambios += [('por_hora', rehechas[ts][1], 'fila', 'borrada', 'repuesta')
                        for ts in a_reponer]
            anotar_correcciones(planilla, 'auditoría', cambios)   # primero la constancia
            if a_corregir:
                escribir_horas(ws, [(numero_fila[ts], valores + [marca])
                                    for ts, (valores, marca) in a_corregir.items()])
            if a_reponer:   # al final de la hoja: el orden de las filas no importa
                agregar_horas(ws, [rehechas[ts] for ts in a_reponer])
            hoja.update(a_corregir)
            hoja.update({ts: datos_hub['muestras'][ts] for ts in a_reponer})
            corregidos = len(cambios)
            print(f'\nCon las muestras del hub: {len(a_corregir)} hora(s) corregida(s) '
                  f'y {len(a_reponer)} repuesta(s)')

    return problemas, corregidos, {ts: f[0] for ts, f in hoja.items()}, comparadas


# ---------- Paso 2: por_dia contra por_hora ----------

def paso_por_dia(planilla, horas, corregir=False):
    """Recalcula por_dia desde las horas de la planilla y lo compara con la hoja.
    Devuelve (cantidad de problemas, cuántos se corrigieron)."""
    print('PASO 2 - por_dia recalculado desde por_hora')

    filas = [[ts] + valores[:-1] for ts, valores in sorted(horas.items())]   # sin muestras
    calculado = calcular_por_dia(tabla_horas(filas))
    columnas = [c for c in calculado.columns if c != 'fecha']
    cuentas = {}
    for fila in calculado.to_dict('records'):
        cuentas[fila['fecha']] = {c: a_numero(fila[c]) for c in columnas}

    # Hoja por_dia: se lee por nombre de columna, no por posición
    ws = planilla.worksheet('por_dia')
    tabla = ws.get_all_values(value_render_option=ValueRenderOption.unformatted)
    encabezado = tabla[0] if tabla else []
    faltan_columnas = [c for c in ['fecha'] + columnas if c not in encabezado]
    if faltan_columnas:
        print(f'\nA la hoja por_dia le faltan columnas: {", ".join(faltan_columnas)}')
        return len(faltan_columnas), 0

    hoja = {}
    numero_fila = {}
    for n, fila in enumerate(tabla[1:], start=2):
        fila = fila + [''] * (len(encabezado) - len(fila))
        datos = dict(zip(encabezado, fila))
        if datos['fecha'] == '':
            continue
        hoja[fecha_texto(datos['fecha'])] = {c: a_numero(datos[c]) for c in columnas}
        numero_fila[fecha_texto(datos['fecha'])] = n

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

    corregidos = 0
    if corregir and distintas:
        anotar_correcciones(planilla, 'auditoría', [('por_dia', fecha, c, celda, cuenta)
                                                    for fecha, c, cuenta, celda in distintas])
        fechas = {d[0] for d in distintas}
        escribir_dias(ws, numero_fila, calculado[calculado['fecha'].isin(fechas)])
        corregidos = len(distintas)
        print(f'\nDías corregidos: {len(fechas)}')
    return problemas, corregidos


def conciliar(hub_url, planilla, exigir_desde=None, corregir=False):
    """Los dos pasos. Devuelve (problemas, cuántos se corrigieron, horas comparadas)."""
    problemas, corregidos, horas, comparadas = paso_por_hora(hub_url, planilla,
                                                             exigir_desde, corregir)
    if problemas > corregidos:
        print(f'\nResultado del paso 1: {problemas} diferencia(s), {corregidos} corregida(s).')
        print('El paso 2 no se corre: con por_hora mal, por_dia arrastra el error.')
        return problemas, corregidos, comparadas
    if problemas:
        print(f'\nResultado del paso 1: {problemas} diferencia(s), todas corregidas.\n')
    else:
        print('\nResultado del paso 1: sin diferencias. por_hora coincide con el hub.\n')

    del_dia, corregidos_dia = paso_por_dia(planilla, horas, corregir)
    if del_dia:
        print(f'\nResultado del paso 2: {del_dia} diferencia(s), {corregidos_dia} corregida(s).')
    else:
        print('\nResultado del paso 2: sin diferencias. por_dia coincide con las cuentas.')
    return problemas + del_dia, corregidos + corregidos_dia, comparadas


def main():
    hub_url, sheet_id, credenciales = leer_config()
    planilla = conectar_google(credenciales).open_by_key(sheet_id)
    problemas, _, _ = conciliar(hub_url, planilla)
    if problemas:
        sys.exit(1)


if __name__ == '__main__':
    main()
