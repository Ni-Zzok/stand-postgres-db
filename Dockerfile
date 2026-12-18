FROM postgres:16.11-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir 'patroni[etcd3]==4.0.6' 'psycopg[binary]==3.2.9'

ENV PATH="/opt/patroni/bin:/usr/lib/postgresql/16/bin:${PATH}"
COPY patroni.yml /etc/patroni.yml

USER postgres
ENTRYPOINT ["patroni", "/etc/patroni.yml"]
CMD []
