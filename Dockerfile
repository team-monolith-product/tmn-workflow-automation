# ===== Builder Stage =====
FROM python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS builder

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    && rm -rf /var/lib/apt/lists/*

# 의존성을 격리된 venv 에 설치하여 런타임 단계로 통째로 복사한다.
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt && pip check

# ===== Production Stage =====
FROM python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS prd

# 환경 변수 설정 (Python 출력 버퍼링 비활성화)
ENV PYTHONUNBUFFERED=1

# 작업 디렉토리 설정
WORKDIR /app

# 한글 폰트 설치 (matplotlib 차트 한글 표시용)
RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-nanum \
    git \
    && rm -rf /var/lib/apt/lists/*

# matplotlib 폰트 캐시 삭제 (새 폰트 인식을 위해)
RUN rm -rf /root/.cache/matplotlib

# builder 에서 설치한 의존성(venv) 복사
ENV PATH="/opt/venv/bin:$PATH"
COPY --from=builder /opt/venv /opt/venv

# 애플리케이션 코드 복사
COPY . .

# 애플리케이션 실행
CMD ["python", "app.py"]
