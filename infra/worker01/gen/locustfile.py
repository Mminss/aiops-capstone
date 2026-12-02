"""Train-Ticket 부하 (Locust). 같은 파일을 두 가지 모드로 쓴다.

MODE=base  : 상시 주기 부하. 목표 rps = BASE_RPS × (1 + AMP·sin(2π·t/PERIOD_SEC)) → 기본 0.5~1.5배, 30분 주기.
             t 는 epoch 초라서 파드를 다시 띄워도 위상이 같다 (meta.json 에 위상 기록 가능).
MODE=surge : 트래픽 증가 장애. TARGET 서비스의 엔드포인트만, 0 → SURGE_RPS 로 RAMP_SEC 동안 선형 증가.

- 사용자 수(USERS)는 고정, 각 사용자의 요청 간격을 USERS/목표rps 로 맞춘다 (사용자를 늘리고 줄이지 않음 → 로그인 폭주 없음).
- auth 평소 트래픽: base 섞기에 로그인을 약 3.8%(LOGIN_WEIGHT) 넣음 → auth 장애가 지표에 보이게.
- 세션 토큰용 로그인(BCrypt, CPU 많이 씀)은 프로세스당 1번, 모든 사용자가 토큰 공유. 토큰 수명 1시간(JWTProvider) → 50분마다,
  또는 401/403 이 오면 다시 로그인.
- 계정은 Train-Ticket 공개 데모 계정 fdse_microservice / 111111.
"""
import math
import os
import random
import threading
import time
from datetime import date, timedelta

from locust import HttpUser, task

MODE = os.getenv("MODE", "base")
USERS = int(os.getenv("USERS", "30"))
BASE_RPS = float(os.getenv("BASE_RPS", "10"))
AMP = float(os.getenv("AMP", "0.5"))
PERIOD = float(os.getenv("PERIOD_SEC", "1800"))
TARGET = os.getenv("TARGET", "")
SURGE_RPS = float(os.getenv("SURGE_RPS", "20"))
RAMP = float(os.getenv("RAMP_SEC", "1800"))
LOGIN_WEIGHT = float(os.getenv("LOGIN_WEIGHT", "0.4"))  # 10 대비 → 전체 요청의 약 3.8%
T0 = time.time()

# 출발 날짜: DEPART_DATE 가 없으면 요청마다 "내일". Train-Ticket 은 지난 날짜 검색에 빈 결과(200)를 주고 basic·seat 를 안 부른다
# (12/02: 고정값 2026-12-01 이 지나 검색 흐름이 끊김). locust-base 는 며칠씩 떠 있으니 시작 때 한 번이 아니라 요청마다 계산.
DEPART = os.getenv("DEPART_DATE")
LOGIN = {"username": "fdse_microservice", "password": "111111", "verificationCode": ""}


def target_rps():
    now = time.time()
    if MODE == "base":
        return BASE_RPS * (1 + AMP * math.sin(2 * math.pi * now / PERIOD))
    return max(0.05, SURGE_RPS * min(1.0, (now - T0) / RAMP))


class Session:
    """프로세스 공유 로그인 토큰."""
    lock = threading.Lock()
    token, user_id, at = None, None, 0.0

    @classmethod
    def get(cls, client, force=False):
        with cls.lock:
            if force or cls.token is None or time.time() - cls.at > 3000:
                r = client.post("/api/v1/users/login", json=LOGIN, name="login", timeout=30)
                d = (r.json() or {}).get("data") or {} if r.ok else {}
                if d.get("token"):
                    cls.token, cls.user_id, cls.at = d["token"], d.get("userId"), time.time()
        return cls.token, cls.user_id


class TrainTicketUser(HttpUser):
    def on_start(self):
        Session.get(self.client)
        self._t = time.time()

    def wait_time(self):
        # 다음 요청까지: (사용자당 간격) - (방금 요청에 걸린 시간), ±10% 흔들기
        iv = USERS / target_rps() * random.uniform(0.9, 1.1)
        return max(0.0, iv - (time.time() - self._t))

    def _call(self, method, path, name, **kw):
        self._t = time.time()
        tok, _ = Session.get(self.client)
        kw.setdefault("timeout", 20)
        with self.client.request(method, path, name=name, catch_response=True,
                                 headers={"Authorization": f"Bearer {tok}"}, **kw) as r:
            if r.status_code in (401, 403):
                Session.get(self.client, force=True)
            if r.status_code >= 400:
                r.failure(f"HTTP {r.status_code}")

    # --- 엔드포인트 (장애 대상 5개 중심) ---
    def order(self):
        _, uid = Session.get(self.client)
        self._call("POST", "/api/v1/orderservice/order/refresh", "order/refresh",
                   json={"loginId": uid, "enableStateQuery": False, "enableTravelDateQuery": False,
                         "enableBoughtDateQuery": False})

    def travel(self):
        self._call("POST", "/api/v1/travelservice/trips/left", "travel/trips/left", json={"startPlace": "Shang Hai", "endPlace": "Su Zhou",
                         "departureTime": DEPART or (date.today() + timedelta(days=1)).isoformat()})

    def route(self):
        self._call("GET", "/api/v1/routeservice/routes", "route/routes")

    def train(self):
        self._call("GET", "/api/v1/trainservice/trains", "train/trains")

    def auth(self):
        # 트래픽 증가(auth) 전용: 로그인 자체가 auth 의 주 부하
        self._t = time.time()
        self.client.post("/api/v1/users/login", json=LOGIN, name="auth/login", timeout=30)

    @task
    def step(self):
        if MODE == "surge":
            getattr(self, TARGET.removeprefix("ts-").removesuffix("-service"))()
            return
        # 평소 섞기 비율: travel 3 : order 3 : route 2 : train 2 : login 0.4 (≈ 3.8%, auth 평소 트래픽.
        # 전체 rps 를 따라 사인파 주기도 같이 탐. 공유 토큰은 건드리지 않음)
        random.choices([self.travel, self.order, self.route, self.train, self.auth],
                       weights=[3, 3, 2, 2, LOGIN_WEIGHT])[0]()
