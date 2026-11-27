# DocuForge PDF — Micro-SaaS API de Generación de PDFs

API REST autoservicio para generar facturas, recibos, reportes y documentos HTML en PDF, con gestión de API Keys, cuotas mensuales y cobros automáticos vía **Mercado Pago**.

## Cómo funciona (operación autosuficiente)

1. **Captación y registro automático (`/` y `/portal`):** El usuario ingresa su email y recibe al instante una API Key en el plan **Free** (50 PDFs/mes).
2. **Consumo por API (`POST /v1/pdf/template` y `POST /v1/pdf/html`):** Autenticación por Bearer Token (`Authorization: Bearer df_live_...`), conteo de cuota y devolución binaria `application/pdf`.
3. **Cobro y upgrade automático (`POST /portal/checkout` + `POST /webhooks/mercadopago`):** El cliente paga con Mercado Pago y el webhook valida firma HMAC-SHA256, consulta el recurso oficial en Mercado Pago y activa el plan **Starter** o **Pro** automáticamente.

## Ejecutar en local (Windows / Linux / Mac)

```powershell
cd C:\Users\adria\.gemini\antigravity\scratch\docuforge-pdf
python -m uvicorn app.main:app --reload --port 8000
```

Luego abre `http://127.0.0.1:8000` en tu navegador.

## Ejecutar tests automatizados

```powershell
python -m unittest discover -s tests -v
```

## Despliegue en la nube a costo $0

El repositorio incluye `render.yaml` y `Dockerfile`:
1. Sube esta carpeta a un repositorio en GitHub.
2. En **Render.com** (o **Koyeb** / **Fly.io**), crea un Web Service en plan Free apuntando al repositorio (o usa `render.yaml`).
3. Configura únicamente estas variables de entorno en el panel:
   - `BASE_URL`: la URL pública asignada (ej. `https://docuforge-pdf.onrender.com`).
   - `MP_ACCESS_TOKEN`: tu Access Token de producción de Mercado Pago Developers.
   - `MP_WEBHOOK_SECRET`: el secreto de firma de webhooks configurado en tu app de Mercado Pago apuntando a `https://TU_URL/webhooks/mercadopago`.
4. (Opcional) Configura un monitor gratuito (ej. UptimeRobot) apuntando a `GET /health` cada 5 minutos para mantener la instancia activa y recibir alertas si cae.

> **Nota sobre persistencia en Render Free:** El plan gratuito de Render reinicia el sistema de archivos efímero; para producción real con persistencia continua, monta un volumen persistente (ej. Fly Volumes o Turso/Litestream) o usa un VPS económico con `DATABASE_PATH=/app/data/docuforge.db`.
