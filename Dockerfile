# Frontend theme revisions (single source of truth; CI reads these exact pins).
# 2026 is the active default theme; 2024 and 2023 are frozen (maintenance-only).
ARG FRONTEND_2026_REF=a61cc7ba34f732d8e4c0e3c45d6f8eb977b04a7f
ARG FRONTEND_2024_REF=6dfc4aab9357f61c8ad8d02635d209dccc31bc03
ARG FRONTEND_2023_REF=81ec1cb2b525d805064dafcdedc544ba1286e29b

# 2026 uses pnpm 11; keep the legacy builders on their own toolchains.
FROM --platform=$BUILDPLATFORM node:24-alpine AS locker-builder
ARG FRONTEND_2026_REF
RUN apk add --no-cache git && npm install --global pnpm@11.18.0
WORKDIR /build/fronted-2026
RUN git init && git remote add origin https://github.com/vastsa/FileCodeBoxNext.git && \
    git fetch --depth 1 origin "${FRONTEND_2026_REF}" && \
    git checkout --detach FETCH_HEAD && \
    pnpm install --frozen-lockfile && VITE_BASE=/themes/2026/ pnpm run build

# 第一阶段：构建前端主题
# 前端产物与 CPU 架构无关，使用原生构建平台避免在 QEMU 中运行 Node/pnpm。
FROM --platform=$BUILDPLATFORM node:24-alpine AS frontend-builder

ARG FRONTEND_2024_REF
ARG FRONTEND_2023_REF

RUN apk add --no-cache git python3 make g++

# 固定 pnpm 版本，不依赖 Node 镜像附带的 Corepack。
RUN npm install --global pnpm@9.15.9

WORKDIR /build

# 克隆并构建固定版本的 2024 主题
RUN git clone --filter=blob:none --no-checkout https://github.com/vastsa/FileCodeBoxFronted.git /build/fronted-2024 && \
    cd /build/fronted-2024 && \
    git fetch --depth 1 origin "${FRONTEND_2024_REF}" && \
    git checkout --detach FETCH_HEAD && \
    pnpm install --frozen-lockfile --prod=false && \
    VITE_GIT_COMMIT="$(git rev-parse HEAD)" pnpm run build

# 克隆并构建固定版本的 2023 主题
RUN git clone --filter=blob:none --no-checkout https://github.com/vastsa/FileCodeBoxFronted2023.git /build/fronted-2023 && \
    cd /build/fronted-2023 && \
    git fetch --depth 1 origin "${FRONTEND_2023_REF}" && \
    git checkout --detach FETCH_HEAD && \
    npm install --legacy-peer-deps && \
    npm run build

# 第二阶段：构建最终镜像
FROM python:3.12-slim-bookworm
ARG APP_VERSION
ARG VCS_REF=unknown
ARG FRONTEND_2026_REF
ARG FRONTEND_2024_REF
ARG FRONTEND_2023_REF
LABEL author="Lan"
LABEL email="xzu@live.com"
LABEL org.opencontainers.image.version="${APP_VERSION}"
LABEL org.opencontainers.image.revision="${VCS_REF}"
LABEL org.opencontainers.image.filecodebox.frontend-2026-revision="${FRONTEND_2026_REF}"
LABEL org.opencontainers.image.filecodebox.frontend-2024-revision="${FRONTEND_2024_REF}"
LABEL org.opencontainers.image.filecodebox.frontend-2023-revision="${FRONTEND_2023_REF}"

WORKDIR /app

# 复制项目文件（通过 .dockerignore 排除不必要的文件）
COPY . .

# 分支镜像使用带提交号的开发版本；正式镜像使用 VERSION 中的版本。
ENV APP_VERSION="${APP_VERSION}"

# 设置时区
RUN ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime && \
    echo 'Asia/Shanghai' > /etc/timezone

# 从构建阶段复制编译好的前端主题
COPY --from=locker-builder /build/fronted-2026/dist ./themes/2026
COPY --from=frontend-builder /build/FileCodeBox/themes/2024 ./themes/2024
COPY --from=frontend-builder /build/fronted-2023/dist ./themes/2023

# 安装系统安全更新 + Python 依赖
# 依赖从带哈希的锁定文件安装（--require-hashes），保证构建可复现、防供应链篡改。
# 清理 apt 缓存，降低镜像噪音与扫描面
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir --require-hashes -r requirements.lock.txt

# 环境变量配置
ENV HOST="0.0.0.0" \
    PORT=12345 \
    APP_ENV="production" \
    LOG_LEVEL="warning" \
    ACCESS_LOG="false" \
    FORWARDED_ALLOW_IPS="" \
    TIMEOUT_KEEP_ALIVE=5 \
    MALLOC_TRIM_THRESHOLD_=65536

EXPOSE 12345

# 生产环境启动命令
# 架构明确为单 worker 异步模式（进程内限流、SQLite 单连接、内置清理任务均按单进程设计）。
# FORWARDED_ALLOW_IPS 默认为空：仅信任直连 IP，避免任意客户端伪造 X-Forwarded-*。
# 若前面有反向代理，请显式设置为代理网段，例如 "10.0.0.0/8,172.16.0.0/12"。
# 容器以 root 运行：兼容存量 root 属主的数据卷，以及 NAS/只读 bind mount。
CMD ["sh", "-c", "access_log_arg=--no-access-log; if [ \"${APP_ENV:-development}\" != \"production\" ] || [ \"${ACCESS_LOG:-false}\" = \"true\" ]; then access_log_arg=--access-log; fi; exec uvicorn main:app --host \"$HOST\" --port \"$PORT\" --workers 1 --log-level \"$LOG_LEVEL\" \"$access_log_arg\" --timeout-keep-alive \"${TIMEOUT_KEEP_ALIVE:-5}\" --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-}\""]
