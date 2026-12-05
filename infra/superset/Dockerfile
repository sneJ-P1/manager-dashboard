FROM docker.io/apache/superset:6.1.0-py312 AS superset-base

FROM docker.io/library/node:24-bookworm-slim AS ru-translations

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global po2json@0.4.5 \
    && python3 -m pip install --break-system-packages --no-cache-dir Babel==2.16.0

COPY --from=superset-base /app/superset/translations/ru/LC_MESSAGES/messages.po /tmp/messages.po
COPY infra/superset/prepare_translations.py /tmp/prepare_translations.py

RUN python3 /tmp/prepare_translations.py /tmp/messages.po /tmp/clean-messages.po \
    && mkdir -p /out \
    && pybabel compile -i /tmp/clean-messages.po -o /out/messages.mo \
    && po2json /tmp/clean-messages.po /out/messages.json --domain superset --format jed1.x

FROM superset-base

USER root
COPY --from=ru-translations --chown=superset:superset /out/messages.mo /app/superset/translations/ru/LC_MESSAGES/messages.mo
COPY --from=ru-translations --chown=superset:superset /out/messages.json /app/superset/translations/ru/LC_MESSAGES/messages.json
RUN uv pip install --python /app/.venv/bin/python --no-deps \
    "psycopg2-binary==2.9.9"
COPY --chown=superset:superset infra/superset/entrypoint.sh /entrypoint.sh
COPY --chown=superset:superset infra/superset/register_dashboard_db.py /app/pythonpath/register_dashboard_db.py
COPY --chown=superset:superset infra/superset/provision_dashboard.py /app/pythonpath/provision_dashboard.py
COPY --chown=superset:superset infra/superset/ensure_operator_role.py /app/pythonpath/ensure_operator_role.py
RUN chmod 0755 /entrypoint.sh
USER superset
ENTRYPOINT ["/entrypoint.sh"]
CMD ["gunicorn", "--bind", "0.0.0.0:8088", "--workers", "2", "--timeout", "120", "superset.app:create_app()"]
