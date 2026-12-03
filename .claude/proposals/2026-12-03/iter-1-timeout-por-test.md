# OLIMPUSSW-1637: límite por test

El pytest actual no tiene límite global: una espera asíncrona sin salida bloquea toda la suite.
Añadir pytest-timeout como dependencia de desarrollo (Poetry y requirements-dev), requerido
por pytest, y declarar el límite en pytest.ini, que ya concentra su configuración.
Medir primero la suite completa y documentar margen para carga alta. El límite cubre fixtures
y cuerpo del test. Validar con un proceso pytest hijo que espera un evento que nunca llega,
comprobando salida no cero y diagnóstico de tiempo; mantener un control que termina normalmente.
Sembrar también una mutación colgada con mutate-gate: el timeout no debe contar como kill.
No modificar runtime, list.py ni roster. Riesgos: falsos positivos bajo carga extrema;
pytest.fail puede parecer una aserción al runner externo. Coordinar ese hallazgo con milk.
Aprobación: milk, mensaje 0bf1e4aa (2026-12-03), confirma ticket, rama y propuesta.
