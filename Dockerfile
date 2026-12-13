FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=1 MALLOC_TRIM_THRESHOLD_=131072
WORKDIR /app
# Cyrillic-capable font needed by Pillow on minimal Linux images.
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core fonts-noto-core ffmpeg \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY tg_to_both.py vk_story_mobile_style.py tg_protected_bridge.py start_protected.py image_branding.py video_media.py x_autopost.py channel_logo.png /app/
CMD ["python", "-u", "/app/tg_to_both.py"]
