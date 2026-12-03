FROM python:3.13-slim-bookworm AS publication
WORKDIR /build
COPY hiwd_company hiwd_company
COPY data data
COPY docs/evidence docs/evidence
COPY deployment/publication.json deployment/publication.json
COPY deployment/revenue-whitelist.json deployment/revenue-whitelist.json
RUN python -B -m hiwd_company.publication --output /approved.json

FROM python:3.13-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libseccomp2 ca-certificates util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: gunicorn==27.0.1
COPY app app
COPY hiwd_company hiwd_company
COPY --from=publication /approved.json /app/approved.json
COPY deployment/start-public.sh /usr/local/bin/start-public
ENV HIWD_PUBLICATION=/app/approved.json HIWD_PUBLIC_DATA=/data PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["sh", "/usr/local/bin/start-public"]
