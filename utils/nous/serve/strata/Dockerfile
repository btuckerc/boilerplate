FROM python:3.13-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libatomic1 libgomp1 libstdc++6 procps && rm -rf /var/lib/apt/lists/*
COPY terminal/requirements.txt /tmp/r.txt
RUN pip install --no-cache-dir jinja2==3.1.6 numpy==2.5.3 regex==2026.9.10 pyyaml==6.0.3 tqdm==4.70.1 requests==2.34.2 pillow==13.0.0 psutil==7.2.2
COPY lockmem.c /tmp/
RUN mkdir -p /opt/strata && gcc -O2 -shared -fPIC -o /opt/strata/lockmem.so /tmp/lockmem.c && apt-get purge -y gcc libc6-dev && apt-get autoremove -y
COPY engine /opt/strata/engine
COPY terminal /opt/strata/terminal
COPY LICENSE strata-serve /opt/strata/
RUN chmod 755 /opt/strata/strata-serve && python -m compileall -q /opt/strata/terminal
ENTRYPOINT ["python3","/opt/strata/strata-serve"]
