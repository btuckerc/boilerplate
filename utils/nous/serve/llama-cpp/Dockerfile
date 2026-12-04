# llama.cpp (Vulkan, host build) + Mesa 26.2 as a nous-serve image, so llama.service, leases,
# nous-eval and rollback treat llama.cpp like any exported vLLM image. Build with build.sh.
FROM ubuntu:26.04
RUN apt-get update && apt-get install -y --no-install-recommends \
      libbsd0 libdisplay-info3 libdrm2 libdrm-amdgpu1 libedit2 libelf1t64 libexpat1 libffi8 \
      libgomp1 libllvm21 libmd0 libssl3t64 libtinfo6 libvulkan1 libwayland-client0 libx11-xcb1 \
      libxau6 libxcb1 libxcb-dri3-0 libxcb-present0 libxcb-randr0 libxcb-shm0 libxcb-sync1 \
      libxcb-xfixes0 libxdmcp6 libxml2-16 libxshmfence1 libzstd1 zlib1g curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY mesa /opt/mesa-26.2
COPY llama /opt/llama
COPY llama-serve /usr/local/bin/llama-serve
ENV VK_DRIVER_FILES=/opt/mesa-26.2/usr/share/vulkan/icd.d/radeon_icd.json \
    LD_LIBRARY_PATH=/opt/mesa-26.2/usr/lib/x86_64-linux-gnu \
    RADV_DEBUG=nocompute
ENTRYPOINT ["/usr/local/bin/llama-serve"]
