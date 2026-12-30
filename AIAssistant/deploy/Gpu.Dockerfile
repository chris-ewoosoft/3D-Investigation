# Deployment only. Store the large CUDA wheel tree in the local model volume.
FROM python@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535
RUN apt-get update && apt-get install -y --no-install-recommends gcc g++ libgomp1 libnuma1 libibverbs1 libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
RUN echo 'uv==0.14.0 --hash=sha256:db600d1278ae358b79cad74f956e1e147a9d234303dbf67c2749bb9f0446bb66' > /tmp/uv.txt \
    && python -m pip install --no-cache-dir --only-binary :all: --require-hashes -r /tmp/uv.txt
COPY vllm-linux.lock /opt/vllm-linux.lock
ENV PYTHONPATH=/runtime/site PYTHONDONTWRITEBYTECODE=1 NVIDIA_DRIVER_CAPABILITIES=compute,utility
ENTRYPOINT ["python", "-m", "vllm.entrypoints.cli.main", "serve"]
