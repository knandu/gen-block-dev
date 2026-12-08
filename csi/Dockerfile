FROM golang:1.27.4 AS go-build
WORKDIR /source/csi
COPY csi/go.mod csi/go.sum ./
RUN go mod download
COPY csi/ ./
RUN CGO_ENABLED=0 go build -trimpath -o /genblock-csi ./cmd/genblock-csi

FROM ubuntu:24.04 AS native-build
RUN apt-get update && apt-get install -y --no-install-recommends \
    autoconf automake build-essential ca-certificates cmake git libtool \
    liburing-dev ninja-build pkg-config \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /dependencies
RUN git clone --depth 1 --branch v1.9 https://github.com/ublk-org/ublksrv.git \
    && cd ublksrv \
    && test "$(git rev-parse HEAD)" = 6d0d922614ec18e6f2b5d476af8d540a1d9c1de8 \
    && autoreconf -fi \
    && ./configure --prefix=/opt/genblock-deps/ublksrv-v1.9 \
       --libdir=/opt/genblock-deps/ublksrv-v1.9/lib \
       --without-libnfs --without-libiscsi --without-gnutls \
    && make -C lib -j2 \
    && make -C lib install LDCONFIG=true \
    && make -C include install \
    && make install-pkgconfigDATA
ENV PKG_CONFIG_PATH=/opt/genblock-deps/ublksrv-v1.9/lib/pkgconfig
ENV LD_LIBRARY_PATH=/opt/genblock-deps/ublksrv-v1.9/lib
WORKDIR /source
COPY CMakeLists.txt ./
COPY include/ include/
COPY src/ src/
RUN cmake -S . -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DBUILD_TESTING=OFF -DGENBLOCK_WITH_EXT2FS=OFF \
    && cmake --build /build \
    && mkdir -p /rootfs/usr/local/bin /rootfs/tmp /rootfs/run /rootfs/dev /rootfs/proc \
    && chmod 1777 /rootfs/tmp \
    && cp /build/genblock /rootfs/usr/local/bin/ \
    && ldd /build/genblock > /dependencies/runtime-libraries \
    && ! grep -q 'not found' /dependencies/runtime-libraries \
    && awk '$(NF-1) ~ /^\// {print $(NF-1)}' /dependencies/runtime-libraries \
       | xargs -r cp --parents -L -t /rootfs

FROM scratch
COPY --from=native-build /rootfs/ /
COPY --from=go-build /genblock-csi /usr/local/bin/genblock-csi
ENV PATH=/usr/local/bin
ENV LD_LIBRARY_PATH=/opt/genblock-deps/ublksrv-v1.9/lib
USER 0:0
ENTRYPOINT ["/usr/local/bin/genblock-csi"]
