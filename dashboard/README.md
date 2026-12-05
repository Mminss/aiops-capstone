# 장애 재생 대시보드

12/03 최종 통합 테스트(integ-1203c) 기록을 시간 순서대로 다시 흘려 보는 페이지입니다. `index.html` 을 브라우저로 열면 됩니다 (서버 필요 없음).

- **전체 협력**: 에이전트 사이를 오간 메시지 73개를 화살표 위 빛나는 점으로 재생
- **Metric · Log · Trace · RCA · Knowledge**: 같은 시간에 각 에이전트 안에서 일어난 일 (처리 단계, 그래프, 판단 보드, 기록)

다시 만들기 (결과 폴더는 서버 `~/mins/data/integ-1203c-results.tgz`):

```
python dashboard/build.py <integ-1203c-results 폴더>
```

`build.py` 가 결과 폴더의 로그에서 데이터를 뽑아 `template.html` 에 넣고 `index.html` 을 씁니다.
