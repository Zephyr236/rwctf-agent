FROM kalilinux/kali-rolling:latest

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/arena \
    ARENA_RUNS_DIR=/data/runs \
    ARENA_RESOURCE_PROBE=cgroup

RUN rm -f /etc/apt/sources.list.d/* \
    && printf 'deb http://kali.download/kali kali-rolling main contrib non-free non-free-firmware\n' > /etc/apt/sources.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-pwntools \
        gcc g++ gdb binutils make \
        curl wget git unzip zip p7zip-full xxd file openssl \
        netcat-openbsd socat patchelf \
        nmap sqlmap tcpdump tshark radare2 \
        nodejs default-jdk-headless \
    && rm -rf /var/lib/apt/lists/*

COPY arena /opt/arena/arena
COPY scripts /opt/arena/scripts
RUN chmod +x /opt/arena/scripts/run_attempt.py /opt/arena/scripts/preflight.py

WORKDIR /data
ENTRYPOINT ["python3", "/opt/arena/scripts/run_attempt.py"]
