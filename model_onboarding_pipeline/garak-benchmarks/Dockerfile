FROM registry.access.redhat.com/ubi9/python-311
WORKDIR /opt/modelops
USER 0
RUN python3 -m pip install --no-cache-dir 'boto3==1.44.17'
COPY benchmark_reports.py evalhub_reader.py garak_logs.py normalize_evalhub_result.py ./
USER 1001
CMD ["python3", "/opt/modelops/benchmark_reports.py"]
