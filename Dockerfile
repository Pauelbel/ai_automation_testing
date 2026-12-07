FROM node:22-bookworm-slim AS reports
RUN npm install --prefix /opt/reports --omit=dev --no-audit --no-fund allure@3.33.0

FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers QA_BROWSER=chromium \
    QA_ALLURE_JS=/opt/reports/node_modules/allure/cli.js QA_DATA_DIR=/data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 xvfb xauth openbox x11vnc novnc websockify \
    && python -m playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 qa && install -d -o qa -g qa /data \
    && install -d -m 700 -o qa -g qa /home/qa/.ai-automation-testing
RUN python -m playwright install chromium
COPY --from=reports /usr/local/bin/node /usr/local/bin/node
COPY --from=reports /opt/reports /opt/reports
COPY docker/entrypoint.sh /app/
COPY qa_app /app/qa_app
USER qa
EXPOSE 8765 6080
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/projects', timeout=3)"
CMD ["xvfb-run", "-a", "-s", "-screen 0 1440x900x24 -nolisten tcp", "sh", "/app/entrypoint.sh"]
