# Headless rewards bot: `python -m rewards_bot.bot run`, no control panel.
# Settings come from .env (passed in by docker-compose), state is written to /app/state,
# which docker-compose maps to a folder on the host. See "Running in Docker" in README.md.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 STATE_DIR=/app/state
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY rewards_bot/ rewards_bot/
# build_version.txt comes with the exe's Docker files (none from source: the [t] makes it optional)
COPY markets.json build_version.tx[t] ./

RUN mkdir -p /app/state

# SIGTERM (docker stop) makes the bot cancel its orders and exit, like Ctrl+C.
STOPSIGNAL SIGTERM
ENTRYPOINT ["python", "-m", "rewards_bot.bot"]
CMD ["run"]
