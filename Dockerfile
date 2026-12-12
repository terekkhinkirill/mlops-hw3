FROM python:3.12.8-slim-bookworm
WORKDIR /workspace
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
COPY . .
CMD ["uvicorn", "nimbus.api:app", "--host", "0.0.0.0", "--port", "8080"]
