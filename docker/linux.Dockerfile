# Linux test environment. BASE is one of PyPA's official wheel-building images:
#   quay.io/pypa/manylinux_2_28_x86_64  (glibc)
#   quay.io/pypa/musllinux_1_2_x86_64   (musl / Alpine)
ARG BASE=quay.io/pypa/manylinux_2_28_x86_64
FROM ${BASE}
ENV RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo PATH=/opt/cargo/bin:$PATH
RUN curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal \
 && /opt/python/cp312-cp312/bin/python -m pip install -q --root-user-action=ignore "maturin>=1.16,<2"
WORKDIR /work
