# FARO y Comunidad · Continuidad del hardening

**Pausa acordada el 23 de diciembre de 2026.** El responsable validó las seis fases en la PC de pruebas y en producción. El último cambio de seguridad confirmado en producción fue `37dcbcf`, en la rama `ui/modernization-v1`. La fase 7 está propuesta y sigue sin iniciar.

## Cuando se pida «vamos a seguir con el hardening»

1. Revisar la rama, el estado de Git y los cambios posteriores a `37dcbcf`. Esa referencia identifica el cierre de la fase 6. El sistema puede haber avanzado desde entonces.
2. Retomar el mínimo privilegio de Windows y SQL Server. Empezar por un diagnóstico de solo lectura en la PC de pruebas. Distinguir la cuenta del servicio `IntranetApp`, la cuenta que se conecta a SQL Server y la cuenta del operador que inicia el servicio.
3. Identificar qué permisos se requieren para operar y cuáles se usan al actualizar el esquema. El arranque llama a `ensure_schema_updates()` desde `app/main.py`. Revisar `app/db/schema.py` antes de proponer una reducción de permisos. Una reducción prematura podría impedir el arranque.
4. Comunicar resultados, incógnitas y recomendaciones antes de modificar permisos. Mantener los permisos actuales de las integraciones con `X-Automation-Token`. Quedó pendiente confirmar su uso y la selección automática de una cuenta administrativa para ciertos informes.
5. Mantener el flujo habitual de desarrollo local, pruebas y validación en la PC de pruebas. El responsable confirma cuándo pasar a producción. Esta nota no autoriza cambios de permisos, publicaciones ni despliegues.

## Historial validado

| Fase | Cambios principales | Commits |
| --- | --- | --- |
| 1 | Dependencias fijadas con hashes, compatibilidad de plantillas, login de Google e informes PDF | `54ac907`, `3cf63c9` |
| 2 | Autenticación, autorización y sesiones por navegador. Inactividad de 60 minutos y máximo de 12 horas | `a384eb9` |
| 3 | Protección de secretos y configuración, alta inicial de administradores separada | `c70f0df` |
| 4 | HTTPS obligatorio, privacidad en respuestas, registros y PDF, vista previa de retención y diagnóstico de cifrado | `66d0b14` |
| 5 | Dominio autorizado, validación de origen, cabeceras de seguridad y límites de uso por IP o usuario | `0d393ab` |
| 6 | Bitácora de seguridad para administradores con permiso de configuración. Registra denegaciones, bloqueos y límites de uso | `37dcbcf` |

## Datos operativos para la próxima sesión

- La PC de desarrollo está separada de las PC de pruebas y producción. El proyecto local se llama `intranet-app-ui-modernization`. En las otras dos PC el proyecto se encuentra en `C:\Users\user\intranet_app`.
- En producción se inicia y detiene **CSIFPR Intranet Application** desde Servicios de Windows (`services.msc`). El comando `net start` devolvió acceso denegado en una consola. El servicio sí arrancó desde la interfaz de Servicios.
- En ambos ambientes se entra por `https://servicios.csifpr.org` mediante Caddy. Verificar el ambiente antes de validar porque comparten dominio. Uvicorn escucha en `127.0.0.1:8000`. El acceso HTTP directo a `/home` debe devolver 403.
- La bitácora de accesos está en `/platform/settings/access-log`. La de seguridad está en `/platform/settings/security-log`, agrupa eventos por minuto y usa la hora de Puerto Rico. Su historial empieza con la fase 6. Solo registra decisiones que llegan a la aplicación.
- Al validar cambios posteriores, comprobar el inicio del servicio, Google, permisos por residencial, reportes PDF, ambas bitácoras y la compatibilidad de las automatizaciones. Usar datos de prueba y evitar credenciales o información de participantes en notas y registros.

## Decisiones pendientes y límites del alcance

- El usuario dejó fuera el cifrado de discos y la protección de respaldos. La organización conserva copias en un repositorio de red y usa respaldos de producción en pruebas. Queda por evaluar la protección existente y la anonimización. El diagnóstico de SQL no acredita por sí solo el cifrado efectivo.
- La vista de retención de 365 días es de consulta. No se autorizó eliminar historial.
- Las seis fases aportan controles técnicos. La conversación sobre ISO 27001 y SOC 2 fue orientativa. Quedan por comprobar los controles institucionales y sus evidencias con IT. No se realizó una auditoría formal ni se estableció un porcentaje de cumplimiento.

## Posibles trabajos posteriores

Estas prioridades son propuestas para discutir cuando se retome el trabajo.

| Fase sugerida | Tema |
| --- | --- |
| 7 | Diagnóstico de mínimo privilegio del servicio de Windows y SQL Server. Revisar las automatizaciones dentro de los límites acordados. |
| 8 | Trazabilidad de consultas, modificaciones y exportaciones de expedientes. |
| 9 | Protección de adjuntos, PDF, Excel, archivos temporales y datos usados en pruebas. |
| 10 | Avisos ante incidentes y bloqueos repetidos. |
| 11 | Cifrado, retención y recuperación de información, según las decisiones de alcance del usuario. |
| 12 | Seguimiento continuo de vulnerabilidades y dependencias. |
| 13 | Controles del proceso de desarrollo y despliegue. |
