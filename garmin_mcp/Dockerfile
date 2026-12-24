FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN pip install --no-cache-dir garminconnect==0.3.22 curl_cffi==0.17.1 mcp==2.4.1 uvicorn==0.58.0
WORKDIR /app
COPY server.py plan.py compteur.py tableau.py page.html /app/
CMD ["python", "/app/server.py"]
