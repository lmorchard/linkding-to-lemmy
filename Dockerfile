FROM python:3.12-alpine

WORKDIR /app
COPY linkding.py lemmy_api.py rss_source.py sync.py ./

RUN mkdir -p /data

ENV LEMMY_STATE_FILE=/data/lemmy-state.json
ENV LEMMY_MAX_PER_RUN=2
ENV LEMMY_LINKDING_MAX_PER_DAY=8
ENV LEMMY_RETRY_CEILING=3

ENTRYPOINT ["python3", "/app/sync.py"]
