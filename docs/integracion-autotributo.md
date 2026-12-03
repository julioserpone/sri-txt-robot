# Integración de comprobantes emitidos con `autotributo`

Esta guía describe el contrato que `autotributo` necesita para pedir, leer y
procesar los **comprobantes electrónicos emitidos** (ventas) que descarga
`sri-txt-robot` en AWS Lambda.

El flujo de **recibidos** no cambia: si el evento no envía `flujo`, el robot se
comporta exactamente como antes y `manifest["descargas"]` sigue siendo la única
fuente de comprobantes recibidos.

## 1. Qué agrega el robot

| Artefacto | Contenido |
| --- | --- |
| `<tipo>-emitidas-<periodo>-<estado>.txt` | Reporte mensual del portal (encabezado + una fila por comprobante emitido). |
| `<tipo>-emitidas-<periodo>-<estado>-claves.json` | Índice del TXT: `clavesAcceso[]`, totales y estado. |
| `<tipo>-emitidas-<periodo>-ride/<estado>/<claveAcceso>.pdf` | RIDE (PDF) de cada comprobante emitido. |
| `manifest.json` | Bloque hermano `emitidas` con el detalle de cada descarga. |

Los estados son los del portal:

| Código | Slug de carpeta | Significado |
| --- | --- | --- |
| `AUT` | `autorizados` | Autorizados |
| `NAT` | `no-autorizados` | No autorizados |
| `PPR` | `por-procesar` | Por procesar |

## 2. Invocación desde `autotributo`

La aplicación ya sella las credenciales con `sodium_crypto_box_seal` y las
envía en `sealed_credentials`. Para pedir emitidos, agregue tres campos al
payload:

```json
{
  "ruc": "1793212211001",
  "periodos": ["2025-12"],
  "flujo": "emitidos",
  "tipos_emitidos": ["01", "07"],
  "estados_emitidos": ["AUT", "NAT", "PPR"],
  "forzar": false,
  "sealed_credentials": "base64(sodium_crypto_box_seal({...}))"
}
```

Reglas del contrato:

- `flujo`: `recibidos` (valor por defecto), `emitidos` o `ambos`.
- `emitidas: true` es un alias de `"flujo": "emitidos"`.
- `tipos_emitidos` tiene prioridad sobre `tipos` en el flujo de emitidos. Si se
  omite, el robot usa `tipos` o, en su defecto, los `tipos_emitidos` del YAML.
- `estados_emitidos` acepta `AUT`, `NAT`, `PPR` y sus etiquetas. Si se omite,
  consulta los tres estados. `estados` funciona como alias.
- `periodos` acepta `YYYY-MM` (mes completo, día a día hasta **ayer**) o
  `YYYY-MM-DD` (una sola fecha anterior a hoy, útil para pruebas). El portal
  rechaza el día actual; el robot calcula "hoy" en la zona horaria de Ecuador.
- `forzar: true` vuelve a descargar aunque el TXT ya exista y esté completo.
- El tipo `06` (guía de remisión) solo existe en emitidos. El flujo de
  recibidos rechaza ese código con un error explícito.

Ejemplos de payload para `SriRobotRequest::toPayload()`:

```php
// Solo emitidos: facturas y retenciones de un mes cerrado.
[
    'flujo' => 'emitidos',
    'tipos_emitidos' => ['01', '07'],
    'estados_emitidos' => ['AUT', 'NAT', 'PPR'],
];

// Recibidos y emitidos en la misma invocación.
[
    'flujo' => 'ambos',
    'tipos' => ['01', '03', '04', '05', '07'],
    'tipos_emitidos' => ['01', '07'],
];

// Prueba puntual de un día.
[
    'flujo' => 'emitidos',
    'periodos' => ['2025-12-01'],
    'tipos_emitidos' => ['01'],
    'estados_emitidos' => ['AUT'],
];
```

> Si `autotributo` amplía `SriRobotRequest`, mantenga `flujo` ausente o en
> `recibidos` por defecto para no cambiar el comportamiento de los runs
> existentes. Los campos nuevos son aditivos.

## 3. Rutas en S3

El robot conserva la jerarquía de recibidos y solo cambia `recibidas` por
`emitidas`:

```text
{ambiente}/{ruc}/{periodo}/
├── facturas-emitidas-{periodo}-autorizados.txt
├── facturas-emitidas-{periodo}-autorizados-claves.json
├── facturas-emitidas-{periodo}-no-autorizados.txt
├── facturas-emitidas-{periodo}-por-procesar.txt
├── facturas-emitidas-{periodo}-ride/
│   ├── autorizados/{claveAcceso}.pdf
│   ├── no-autorizados/{claveAcceso}.pdf
│   └── por-procesar/{claveAcceso}.pdf
└── manifest.json
```

Ejemplo real:

```text
produccion/1793212211001/2025-12/facturas-emitidas-2025-12-autorizados.txt
produccion/1793212211001/2025-12/facturas-emitidas-2025-12-autorizados-claves.json
produccion/1793212211001/2025-12/facturas-emitidas-2025-12-ride/autorizados/0412202501179321221100120020010000011771234567816.pdf
```

El nombre del TXT y del JSON usa siempre el **mes** del período. Una corrida
diaria (`2025-12-01`) escribe el mismo archivo mensual, pero solo con las filas
de ese día; el manifiesto registra qué días cubre.

## 4. Leer el manifiesto

La raíz sigue siendo solo de recibidos:

```json
{
  "ambiente": "produccion",
  "ruc": "1793212211001",
  "periodo": "2025-12",
  "descargas": [],
  "totalClaves": 0,
  "emitidas": {
    "descargas": [
      {
        "tipo": "01",
        "tipoEtiqueta": "Factura",
        "estado": "AUT",
        "estadoEtiqueta": "Autorizados",
        "claveTxt": "produccion/1793212211001/2025-12/facturas-emitidas-2025-12-autorizados.txt",
        "bytes": 60766,
        "totalClaves": 458,
        "diasConsultados": 31,
        "diasConsultadosLista": ["2025-12-01", "2025-12-02"],
        "diasConDatos": 26,
        "diasSinDatos": ["2025-12-06"],
        "ridesDescargados": 443,
        "ridesOmitidosExistentes": 15,
        "totalRides": 458,
        "rutasRide": [
          "produccion/1793212211001/2025-12/facturas-emitidas-2025-12-ride/autorizados/<clave>.pdf"
        ]
      }
    ],
    "totalClaves": 458,
    "totalRides": 458
  },
  "ejecucion": { "origen": "autotributo", "estado": "ok" }
}
```

Puntos importantes para `autotributo`:

- **No** use `manifest["descargas"]` para emitidos. Use
  `manifest["emitidas"]["descargas"]`.
- `manifest["totalClaves"]` sigue siendo solo de recibidos. El total de
  emitidos es `manifest["emitidas"]["totalClaves"]`.
- `totalRides` incluye los RIDE que ya existían (`ridesOmitidosExistentes`), no
  solo los descargados en esta corrida.
- `diasConsultadosLista` permite validar cobertura. Un TXT con menos días que
  el rango pedido está incompleto y el robot lo recompondrá en la siguiente
  corrida mensual sin necesidad de `forzar`.
- Si un período no tiene documentos, no se escribe TXT y el manifiesto conserva
  lo que ya existiera. El resumen de la invocación lo reporta en `sinDatos`.

Ejemplo de lectura en Laravel:

```php
use Illuminate\Support\Facades\Storage;

$manifest = json_decode(
    Storage::disk('sri')->get("produccion/{$ruc}/{$periodo}/manifest.json"),
    true,
    512,
    JSON_THROW_ON_ERROR,
);

if (($manifest['ambiente'] ?? null) !== $ambiente
    || ($manifest['ruc'] ?? null) !== $ruc
    || ($manifest['periodo'] ?? null) !== $periodo) {
    throw new RuntimeException('El manifiesto no corresponde al run.');
}

$emitidas = $manifest['emitidas']['descargas'] ?? [];

foreach ($emitidas as $descarga) {
    $tipo = $descarga['tipo'];          // 01, 07, ...
    $estado = $descarga['estado'];      // AUT, NAT, PPR
    $txt = Storage::disk('sri')->get($descarga['claveTxt']);
    $indice = json_decode(
        Storage::disk('sri')->get(
            str_replace('.txt', '-claves.json', $descarga['claveTxt'])
        ),
        true,
        512,
        JSON_THROW_ON_ERROR,
    );
    // $indice['clavesAcceso'] trae las claves del TXT.
    // $descarga['rutasRide'] trae los PDF de cada comprobante.
}
```

El JSON de claves de emitidos tiene esta forma:

```json
{
  "ambiente": "produccion",
  "ruc": "1793212211001",
  "periodo": "2025-12",
  "flujo": "emitidos",
  "tipo": "01",
  "tipoEtiqueta": "Factura",
  "estado": "AUT",
  "estadoEtiqueta": "Autorizados",
  "archivo": "facturas-emitidas-2025-12-autorizados.txt",
  "total": 458,
  "clavesAcceso": ["0412202501179321221100120020010000011771234567816"]
}
```

## 5. Formato del TXT

El TXT de emitidos **no** es una lista de claves: es el reporte del portal.
Conserva el encabezado y concatena las filas de todos los días, deduplicando
por `CLAVE_ACCESO`:

```text
COMPROBANTE  SERIE_COMPROBANTE  CLAVE_ACCESO  FECHA_AUTORIZACION  FECHA_EMISION  VALOR_SIN_IMPUESTOS  IVA  IMPORTE_TOTAL
Factura      001-001-000000018  04122025...   04/12/2025 13:43:58  04/12/2025 ... 2202.27              0    2202.27
```

Por eso:

- No pase este TXT a `AccessKeyListParser`: tiene encabezado y columnas.
- Use `clavesAcceso` del `-claves.json` o extraiga la columna `CLAVE_ACCESO`.
- El RIDE es un PDF; no es un XML de autorización y no debe enviarse al
  parser fiscal de comprobantes.

## 6. Respuesta síncrona y callback

En una invocación `RequestResponse`, la respuesta incluye:

```json
{
  "ambiente": "produccion",
  "periodos": ["2025-12"],
  "descargados": [],
  "omitidos": [],
  "sinDatos": [],
  "fallos": [],
  "totalClaves": 0,
  "emitidas": [
    {
      "tipo": "01",
      "estado": "AUT",
      "totalClaves": 458,
      "diasConsultados": 31,
      "diasConDatos": 26,
      "ridesDescargados": 443,
      "ridesOmitidosExistentes": 15,
      "totalRides": 458
    }
  ],
  "totalClavesEmitidas": 458,
  "totalRides": 458
}
```

El callback firmado (`sri.robot.finished`) lleva el mismo bloque en
`result`, además de `status`, `event_id`, `ruc`, `periodos`, `started_at`,
`finished_at` y `error`.

Para un run asíncrono (`InvocationType=Event`), la respuesta inmediata solo
trae el `RequestId`; el resultado real llega por callback o por reconciliación
en S3. `autotributo` debe seguir usando la reconciliación como fuente de
verdad y el callback solo como acelerador.

## 7. Idempotencia y cobertura

- Un TXT mensual completo se omite en la siguiente corrida y **no abre
  Chrome**.
- Si el TXT cubre solo parte del rango pedido (por ejemplo, una prueba diaria),
  la corrida mensual lo vuelve a descargar y lo recompone.
- Los RIDE que ya existen en S3 no se vuelven a descargar; se cuentan en
  `ridesOmitidosExistentes`.
- `forzar: true` ignora el TXT existente y consulta de nuevo el portal. Úselo
  solo para reintentos explícitos o pruebas.
- Un período futuro no abre el navegador y se reporta en `sinDatos`.
- El mes en curso se consulta solo hasta **ayer**: el portal exige una fecha
  estrictamente anterior al día actual, por lo que los comprobantes de hoy
  estarán disponibles en la corrida del día siguiente.

## 8. Límites operativos

La pantalla de emitidos solo permite **un día, un tipo y un estado por
consulta**. Por eso el costo crece con `días × tipos × estados`:

- Un mes completo con 6 tipos y 3 estados son cientos de consultas y puede
  acercarse al timeout de 900 s de Lambda.
- Para producción, prefiera una invocación por tipo/estado o divida el mes en
  varios runs. El robot es idempotente, así que se puede reintentar sin
  duplicar trabajo.
- `06` (guía de remisión) solo está disponible en emitidos.
- Los comprobantes emitidos no tienen carpeta `*-xml/`: el robot guarda TXT,
  JSON de claves, RIDE y manifiesto.

## 9. Checklist de integración en `autotributo`

1. Extender `SriRobotRequest`/`toPayload()` con `flujo`, `tipos_emitidos` y
   `estados_emitidos`, manteniendo `recibidos` por defecto.
2. Decidir si los emitidos se piden en el mismo run (`ambos`) o en un run
   separado. Un run separado simplifica la reconciliación y evita mezclar
   totales.
3. Reconciliar el período con `manifest["emitidas"]`, no con
   `manifest["descargas"]`.
4. Validar `ambiente`, `ruc`, `periodo`, `tipo`, `estado`, `bytes` y `total`
   contra el TXT/JSON antes de importar.
5. Leer `clavesAcceso` del JSON de emitidos; no reutilizar el parser de listas
   de claves sobre el TXT del portal.
6. Tratar los RIDE como adjuntos PDF, no como XML.
7. Recordar que un período sin documentos es normal: no debe marcar el run como
   fallo técnico.
8. Para pruebas, usar un día concreto (`YYYY-MM-DD`) y luego el mes completo;
   el robot recompone el TXT parcial automáticamente.
