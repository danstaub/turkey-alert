FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "Pillow>=11.3,<13"
COPY server.py turkey_alert.py alert_maps.py sketch_map.py test_alert_maps.py ./
RUN python -m unittest test_alert_maps
COPY subscribers.json ./
# .env is NOT copied: set env vars in your host (Railway / Fly.io / VPS)
ENV PORT=8000
EXPOSE 8000
CMD ["python3", "server.py"]
