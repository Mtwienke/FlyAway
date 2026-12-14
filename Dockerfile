FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir /data /snapshot && chown 10001:10001 /data /snapshot
COPY flyaway/ flyaway/
COPY analytics/export.py analytics/export.py
USER 10001:10001
CMD ["uvicorn", "flyaway.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
