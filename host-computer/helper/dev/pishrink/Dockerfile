FROM debian:bookworm

RUN apt update && apt install -y wget parted gzip pigz xz-utils udev e2fsprogs dosfstools mtools python3-minimal && apt clean

ENV LANG=C.UTF-8
ENV TERM=xterm-256color
ENV DEBIAN_FRONTEND=noninteractive
WORKDIR /workdir

COPY pishrink.sh /usr/local/bin/pishrink
RUN chmod +x /usr/local/bin/pishrink
ENTRYPOINT [ "/usr/local/bin/pishrink" ]

COPY capture.sh /usr/local/bin/capture.sh
COPY assemble.sh /usr/local/bin/assemble.sh
