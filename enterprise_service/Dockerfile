FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY enterprise_service/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir /app/state \
    && chown 10001:10001 /app/state
COPY enterprise_service/*.py /app/enterprise_service/
COPY infra/cloud_execution.py infra/enterprise.py infra/trading_workers.py /app/infra/
COPY infra/aws/compute.py infra/aws/trading.py /app/infra/aws/
COPY scripts/reconcile_cloud_launch.py /app/scripts/
USER 10001:10001
ENTRYPOINT ["python", "-m", "uvicorn", "enterprise_service.aws:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8090", "--ws", "none", "--no-access-log", "--limit-concurrency", "32"]
