ARG FETCH_IMAGE
ARG MODEL_BASE
FROM ${FETCH_IMAGE} AS fetch
WORKDIR /opt/modelops
COPY requirements.lock fetch_model.py source.json ./
RUN python3 -m pip install --no-cache-dir -r requirements.lock
RUN python3 fetch_model.py --spec source.json --output /tmp/modelcar-models

FROM ${MODEL_BASE}
COPY --from=fetch --chown=1001:0 /tmp/modelcar-models/ /models/
USER 1001
