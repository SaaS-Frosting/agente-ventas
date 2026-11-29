# Imagen del Agente de ventas WhatsApp (FastAPI + Claude API)
FROM python:3.11.16-slim
WORKDIR /app

# Primero solo las dependencias: así Docker reutiliza esta capa si el código cambia
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Código del agente. config/, knowledge/ y data/ se montan como volúmenes en
# docker-compose.yml para poder editarlos sin reconstruir la imagen.
COPY . .
RUN mkdir -p /app/data

EXPOSE 8000
CMD ["uvicorn", "agent.main:app", "--host", "0.0.0.0", "--port", "8000"]
