# Validación de datos de Faro

Desde Automatizaciones → Faro → Validación de datos (`/automatizaciones/faro/validacion`),
los usuarios autorizados revisan inconsistencias y registran su seguimiento. La gestión
presupuestaria sigue siendo el prototipo independiente existente.

## Alcance y reglas

- Filtros por propuesta (nombre), residencial, año y uno o varios meses.
  Los meses reutilizan el selector desplegable múltiple de los reportes de Faro,
  con nombres completos y «Seleccionar todos». El año usa un desplegable con el
  mismo estilo; se conserva el rango admitido de 2000 a 2100.
- Los expedientes abarcan todas las inscripciones vinculadas a la propuesta,
  incluidas las inactivas y las estancias históricas, independientemente del período.
- Las sesiones se limitan a los meses seleccionados, hasta la fecha de consulta.
  Se revisan participaciones confirmadas y horas mayores de cero y hasta 24.
  El modelo actual no tiene estados de sesión borrador/cancelada: no se presume su existencia.
- En **Expedientes → Revisar grado** se compara el último grado numérico
  registrado de un año escolar con el del año inmediatamente anterior. La regla
  señala descensos y avances de más de un grado, aunque no haya promedio.
  Se excluyen EE, K, grados vacíos y años no consecutivos. La entrega tardía
  de junio de 2026 de la propuesta 2025-000094-B corresponde al cierre 2025–2026.
  El hallazgo pertenece a la propuesta y al residencial del segundo registro.
  Las consultas locales requieren que ambos registros pertenezcan al residencial
  autorizado. Los casos entre residenciales se atienden desde supervisión global.
  La revisión abarca el historial, independientemente del filtro de asistencias.
  En el detalle se pueden abrir Progreso estudiantil y los dos informes de notas.
  La alerta no cambia el grado ni confirma una promoción.
- En un avance de más de un grado, el usuario del residencial, supervisión o
  administración puede marcar **Promoción por examen** después de verificar
  el caso. El hallazgo pasa a **Justificado** y conserva usuario, fecha, grados
  y observación opcional. La ficha y el resumen anual de Progreso estudiantil
  muestran la confirmación y cuentan la promoción en el cierre del año anterior.
  Una nueva entrega con los mismos grados, años, propuestas y residenciales
  conserva la justificación. Un cambio que siga siendo inconsistente requiere
  otra revisión. La opción no aplica a descensos.
- **Promoción de grado** se calcula al consultar cada cierre de mayo, incluidos
  los anteriores. Se compara el último grado registrado en cada uno de
  dos años consecutivos de agosto a mayo, incluso si cambia la propuesta o
  falta el promedio. Se respeta el cierre tardío de junio de 2026. El filtro
  de propuesta define el listado del año consultado. La comparación de grados
  para el cierre abarca las propuestas del ámbito residencial seleccionado.
  Un avance de un grado entre 1.º y 12.º cuenta como **Pasó de grado · Automático**. Para contar
  un salto mayor debe constar una promoción por examen para esa transición
  exacta. Una justificación por otro motivo no confirma el ascenso.
- El resultado se cuenta una vez por estudiante y año, en el residencial
  del cierre. En un traslado, solo una consulta que abarque ambos residenciales
  puede usar los grados de los dos. Repeticiones, descensos, graduaciones y
  datos no comparables quedan pendientes de verificación. Consultar el
  reporte no crea eventos. La última decisión manual vigente para el grado
  y residencial, incluso **Por confirmar**, tiene prioridad sobre el cálculo.
- En **Reportes → Progreso estudiantil**, cada usuario puede abrir las dos filas
  de Notas y corregir el grado en los informes editables de su residencial.
  Los períodos cerrados y las propuestas finalizadas conservan la consulta.
  La ficha permite documentar el motivo de un cambio cuando ambos grados
  pertenecen al residencial activo y la inscripción sigue vigente. Los usuarios
  que solo tienen acceso a Faro pueden hacer esta revisión en la propia ficha
  sin obtener acceso al catálogo de Automatizaciones.
- El usuario del residencial también puede corregir el resultado de cierre
  desde el 31 de mayo si el expediente, la última entrega y la confirmación
  más reciente corresponden a su residencial activo. Cada corrección añade
  una revisión al historial. Una confirmación de otro residencial requiere
  intervención de supervisión.
- Los filtros de propuestas y residenciales admiten varias casillas. La vista
  local conserva su único residencial autorizado. **Volver al listado** restaura
  los filtros y **Volver al hallazgo** regresa al detalle de origen cuando se
  consulta la ficha desde Validación.
- Se revisan expediente, nombre, primer apellido, género válido, nacimiento faltante
  o posterior a la fecha de referencia, y edades calculadas mayores de 120 años.
  No existe un campo independiente de edad: se calcula desde el nacimiento.
- También se señalan los datos operativos vacíos: edificio, apartamento, grupo y
  composición familiar, escolaridad, fuente y rango de ingreso, VCA,
  primera participación y estatus. Esta revisión de integridad incluye campos que
  el formulario permite guardar vacíos; no cambia las reglas de guardado.
  La inicial y el segundo apellido siguen siendo opcionales. «NO», «0», apartamentos
  alfanuméricos y una casilla de jefe de familia sin marcar no se tratan como vacíos.
- Relación familiar queda fuera del análisis, tanto en inscripciones vigentes como
  históricas. El campo sigue disponible en el expediente. Los hallazgos anteriores
  de esa regla dejan de mostrarse y contarse inmediatamente; sus registros de
  seguimiento se conservan y revalidar los cierra como una regla que dejó de aplicar.
- Los campos adicionales activos y obligatorios se revisan sin señalar los opcionales
  vacíos. En una estancia histórica se usa la captura del traslado, nunca los valores
  actuales; solo se revisan campos existentes antes de la salida cuando hay captura.
- Los posibles duplicados son pares de personas distintas con nombre completo
  normalizado (espacios, mayúsculas y acentos) y nacimiento iguales en la misma
  propuesta. Se utiliza la inscripción vigente o más reciente por persona; las
  múltiples estancias del mismo participante no se comparan como personas distintas.
  La participación en otro programa o propuesta no constituye por sí misma un duplicado.
- Las coincidencias requieren revisión humana; no hay fusión, borrado ni reparación automática.

## Acceso y seguimiento

Los hallazgos se consultan en tres vistas:

- **Por residencial:** resumen de hallazgos abiertos con accesos a sus expedientes
  y actividades. Las columnas cuentan hallazgos, no personas ni sesiones.
- **Expedientes:** datos incompletos o inconsistentes y posibles duplicados; la
  revisión sigue abarcando todos los expedientes, sin limitarla al mes seleccionado.
- **Actividades:** problemas de horas o participaciones de las sesiones del período.
  Los errores de una sesión se agrupan en una fila y su detalle permite consultarlos
  juntos, incluidos otros estados. Cada hallazgo conserva su seguimiento individual.

Cambiar de vista conserva propuesta, residencial, meses y estado. Aplicar filtros,
asignar seguimiento, justificar o revalidar conserva la vista activa. Los enlaces
anteriores `view=findings` siguen funcionando; `kind=attendance` abre Actividades.
Revalidar sigue revisando el alcance completo, independientemente de la vista.

Se requieren los permisos existentes `access_automation` y `access_faro`, una sesión
vigente y el contexto residencial autorizado. No se conceden permisos automáticamente.
Administración y supervisión en contexto global pueden revisar todos los residenciales;
en contexto residencial quedan limitados a ese alcance. El facilitador solo ve su
residencial activo; viewer consulta, sin operaciones de escritura.

La consulta detecta hallazgos sin escribir en la base de datos. Revalidar registra los
hallazgos y confirma cuáles dejaron de presentar el problema. Asignar seguimiento
registra responsable funcional (facilitador del residencial o supervisión), fecha límite,
indicaciones y autor; no marca el caso resuelto. Las coincidencias entre residenciales se
asignan a supervisión y no se muestran al facilitador que carece de acceso a ambos.

Las excepciones de otros tipos de hallazgo siguen reservadas a administración
y supervisión. Si cambia la evidencia, el caso vuelve a pendiente. Se conservan
sus eventos, también si el registro
original se elimina posteriormente. La eliminación de una propuesta con este historial
se bloquea: se debe desactivar o finalizar para conservarlo. Los formularios verifican
CSRF, permisos, alcance y versión del hallazgo, evitando sobrescribir una revisión
simultánea o actuar sobre datos ya cambiados.

Las tarjetas cuentan hallazgos abiertos, personas únicas afectadas, sesiones únicas y
residenciales afectados. El resumen por residencial desglosa tipos, pendientes sin
asignar y vencidos. Un par que involucra dos residenciales aparece en ambos; el total
global cuenta ese par una sola vez. El filtro de tipo/estado afecta la lista, no los
indicadores del alcance completo. El detalle muestra hasta 50 eventos recientes.

La lista agrupa los hallazgos de una misma persona y número de expediente en una fila,
aunque pertenezcan a varias propuestas. No identifica personas por nombre ni une
expedientes de personas distintas que tengan por error el mismo número.
Se pagina por grupos, sin separar los errores de un expediente entre páginas; el
filtro de estado conserva su efecto sobre la lista. «Ver todos» abre el detalle con
todos los hallazgos autorizados de ese expediente, incluidos otros estados y posibles
duplicados, aunque no coincidan con el filtro de estado. Cada error indica su propuesta
y si corresponde a una estancia histórica. Los números anteriores y actuales distintos
siguen separados; ningún dato histórico se sobrescribe. Cada error mantiene su propia
clave, asignación, justificación e historial; corregir uno no cierra los demás.

## Actualización en la PC de pruebas

1. Actualizar `ui/modernization-v1` y reiniciar la aplicación.
2. El arranque crea `faro_validation_issues` y `faro_validation_events`, de forma
   aditiva y repetible. No actualiza participantes, propuestas, asistencias ni reportes.
3. Con una cuenta que tenga acceso a Automatizaciones y Faro, abrir el nuevo módulo.
4. Comparar un mes y varios meses: los pendientes demográficos deben permanecer.
5. Revisar el resumen por residencial, comparar un posible duplicado y asignar seguimiento.
6. Corregir un dato desde su pantalla original y revalidar para confirmar el cierre.
7. Comprobar facilitador, viewer, excepciones justificadas y consulta de un traslado.

Revertir el código puede conservar ambas tablas y su historial; no hace falta eliminarlas.
No se realizan despliegues en producción desde esta funcionalidad.

## Verificación

Pruebas con datos sintéticos aislados:

```powershell
python -B -m unittest tests.test_data_validation.DataValidationTests tests.test_data_validation_routes.DataValidationRoutes tests.test_automation_mockup
```

La suite SQL Server exige `FARO_MIGRATION_TEST_DSN` apuntando a una instancia de pruebas
con permiso de crear bases. Crea y elimina exclusivamente su base temporal con prefijo
`Faro_Validation_Test_`; no utiliza la base de la aplicación. Comprueba migración repetida,
conservación de asistencias, dos asignaciones concurrentes y más de 2,100 expedientes.

```powershell
python -B -m unittest tests.test_data_validation_sqlserver.DataValidationSQLServer
```
