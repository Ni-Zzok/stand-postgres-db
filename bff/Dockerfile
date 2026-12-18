FROM python:3.12-bookworm
RUN pip install --no-cache-dir 'psycopg[binary]==3.2.9'
WORKDIR /app
COPY bff/server.py schema.sql ./
USER nobody
EXPOSE 8000
CMD ["python", "-u", "server.py"]
