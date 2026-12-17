FROM kalilinux/kali-rolling:latest

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/arena \
    ARENA_RUNS_DIR=/data/runs \
    ARENA_RESOURCE_PROBE=cgroup \
    ARENA_SOLVER_UID=1000 \
    ARENA_SOLVER_GID=1000

RUN rm -f /etc/apt/sources.list.d/* \
    && printf 'deb http://kali.download/kali kali-rolling main contrib non-free non-free-firmware\n' > /etc/apt/sources.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        kali-linux-headless \
        seclists wordlists \
        python3 python3-pip python3-pwntools \
        python3-z3 python3-sympy python3-numpy python3-scipy python3-pil \
        python3-pycryptodome python3-scapy python3-bs4 python3-lxml cython3 \
        python3-requests python3-httpx python3-flask python3-jwt python3-cryptography python3-openssl python3-rsa \
        gcc g++ gdb binutils make clang libssl-dev libffi-dev \
        curl wget git unzip zip p7zip-full xxd file openssl \
        netcat-openbsd socat patchelf \
        nmap sqlmap tcpdump tshark radare2 \
        nodejs default-jdk-headless php-cli default-mysql-client \
        jq sqlite3 fcrackzip hashcat john \
    && useradd -u 1000 -m -s /bin/bash solver \
    && ln -s /usr/lib/python3/dist-packages/Cryptodome /usr/lib/python3/dist-packages/Crypto \
    && rm -rf /var/lib/apt/lists/*

COPY arena /opt/arena/arena
COPY scripts /opt/arena/scripts
RUN chmod +x /opt/arena/scripts/run_attempt.py /opt/arena/scripts/preflight.py

WORKDIR /data
ENTRYPOINT ["python3", "/opt/arena/scripts/run_attempt.py"]
