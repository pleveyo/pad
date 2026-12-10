# Base image with Python 3.12 and Playwright pre-installed.
# Keep this tag and the playwright version in requirements.txt the same, so the browser matches.
FROM mcr.microsoft.com/playwright/python:v1.65.3-noble

# Install ffmpeg for media merging
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python requirements
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Chromium for this Playwright version (a no-op when the base image already has it)
RUN playwright install chromium

# Copy application files (runtime data is mounted at /app/data)
COPY pad.py media_fix.py config.json ./
COPY templates ./templates

# Expose web server port
EXPOSE 5000

# Default entry point
CMD ["python", "pad.py"]
