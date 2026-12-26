FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git xvfb xauth libgtk-3-0 libasound2 libjack-jackd2-0 libgl1 libx11-6 libxext6 libxi6 libxrandr2 libxcursor1 libxinerama1 libfontconfig1 lua5.4 ffmpeg python3 && rm -rf /var/lib/apt/lists/*
ARG REAPER_VERSION=7.82
RUN v=$(echo "$REAPER_VERSION" | tr -d .) && curl -fL "https://www.reaper.fm/files/7.x/reaper${v}_linux_x86_64.tar.xz" -o /tmp/reaper.tar.xz && tar -xJf /tmp/reaper.tar.xz -C /opt && mv /opt/reaper_linux_x86_64/REAPER /opt/reaper && rm /tmp/reaper.tar.xz
RUN git clone --depth 1 https://github.com/rizesky/reaper-linux-mcp.git /opt/reaper-mcp
ENV HOME=/root
RUN mkdir -p /root/.config/REAPER/Scripts && printf '%s\n' 'dofile("/opt/reaper-mcp/bridge/reaper_mcp_bridge.lua")' > /root/.config/REAPER/Scripts/__startup.lua
CMD ["xvfb-run","-a","/opt/reaper/reaper","-newinst","-nosplash"]
