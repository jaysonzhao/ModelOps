FROM registry.access.redhat.com/ubi9/python-311
WORKDIR /opt/modelops
USER 0
COPY runner.py garak_owasp_2025.py owasp-llm-2025-crosswalk.json ./
RUN python3 -m pip install --no-cache-dir 'garak==0.15.0' 'kubernetes==34.1.0' && chmod -R a+rX /opt/modelops
USER 1001
