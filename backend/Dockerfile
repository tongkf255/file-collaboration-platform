ARG PYTHON_BASE
FROM ${PYTHON_BASE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.runtime.txt /app/requirements.runtime.txt
RUN pip install --no-cache-dir --index-url https://repo.huaweicloud.com/repository/pypi/simple -r requirements.runtime.txt
COPY src /app/src
COPY migrations /app/migrations
COPY alembic.ini /app/alembic.ini
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "file_platform.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
