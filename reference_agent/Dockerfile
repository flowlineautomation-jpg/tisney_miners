# The base image is pinned by digest: the platform's Dockerfile policy refuses anything else (DF-FROM-PIN). Refresh it on purpose, never by
# accident:  docker buildx imagetools inspect python:3.12-slim   (the "Digest:" line; this one was read on 2026-12-16)
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

# Dependencies are installed HERE, at build time, from the lockfile, never when the container starts. This agent uses only the Python
# standard library, so there is nothing to install. If you add a package, pin it (and what it pulls in) in requirements.lock and
# uncomment these two lines:
# COPY requirements.lock .
# RUN pip install --no-cache-dir -r requirements.lock

COPY src ./src

# Optional knobs (the container's environment at run time is only the platform's BOOK_* values, so a setting belongs here). All have defaults in
# src/config.py; set one only after trying it on your own tasks:
#   ENV TISNEY_TEXT_MODEL=google/gemini-2.5-flash-lite  TISNEY_VISION_MODEL=google/gemini-2.5-flash-lite  TISNEY_IMAGE_MODEL=google/gemini-2.5-flash-image
#   ENV TISNEY_COVER_REFERENCE=1     # draw later pages with the cover attached (an image edit): off by default, see README

# The workspace named in agent_manifest.yaml. (The sandbox mounts its own, empty, over /work; the agent creates what it needs there.)
RUN mkdir -p /work/output && chown -R 10001:10001 /work

# A non-root user, by number.
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "src.main"]
