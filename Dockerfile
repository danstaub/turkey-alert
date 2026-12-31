FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "Pillow>=11.3,<13" tzdata "timezonefinder>=7,<9"
COPY server.py turkey_alert.py alert_maps.py sketch_map.py alert_preferences.py test_alert_maps.py test_alert_preferences.py contact_backfill.py test_contact_backfill.py contact_signup_smoke.py daily_recaps.py test_daily_recaps.py test_near_duplicate.py ./
RUN python -m unittest test_alert_maps test_alert_preferences test_contact_backfill test_daily_recaps test_near_duplicate
COPY subscribers.json ./
# .env is NOT copied: set env vars in your host (Railway / Fly.io / VPS)
ENV PORT=8000
EXPOSE 8000
CMD ["python3", "server.py"]
