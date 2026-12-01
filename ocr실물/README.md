# 실제 문제집 사진 OCR 평가 (`ocr실물`)

실제 학생 문제집 사진 10장(풀이 흩어짐 5장 + 겹침·덧쓰기 5장)의 OCR 결과를
**정답 텍스트(Ground Truth)** 와 비교해 CER / WER / Exact Match를 계산한다.

> **이 하네스는 OCR API를 호출하지 않는다.**
> Google Vision·Mathpix·HTTP 요청·호출 원장 접근이 없다. 이미 만들어진 OCR 결과
> JSON/TXT를 읽기만 한다. 서버 재시작도, AI① 분석 코드 변경도 하지 않는다.

---

## 1. 폴더 구성

```text
ocr실물/
  KakaoTalk_*.jpg          실제 촬영 이미지 (사용자 제공)
  evaluate_ocr.py          평가 실행기
  metrics.py               CER/WER/EM 순수 함수
  manifest.csv             이미지 ↔ 정답 ↔ OCR 결과 ↔ 그룹
  ground_truth/            <이미지 stem>.txt  (사람이 작성)
  ocr_results/             <이미지 stem>.json 또는 .txt (별도 OCR 실행 결과)
  reports/<timestamp>/     report.json · per_image.csv · report.md
  tests/                   지표·로더 단위 테스트 (API 호출 없음)
```

이미지·정답·OCR 결과·리포트는 `.gitignore` 대상이다. 저장소에 학생 이미지나
풀이 원문을 커밋하지 않는다.

---

## 2. 빠른 시작

```powershell
# 1) 폴더·manifest·빈 정답 파일 생성 (기존 파일은 건드리지 않음)
.venv\Scripts\python ocr실물\evaluate_ocr.py --init

# 2) 정답 작성
#    ocr실물\ground_truth\KakaoTalk_....txt 를 열어 이미지의 문제/풀이를 그대로 적는다.

# 3) 승인된 OCR 결과를 ocr_results\KakaoTalk_....json 에 저장
#    (이 하네스는 OCR을 실행하지 않는다 — 아래 4절 형식 참조)

# 4) 평가
.venv\Scripts\python ocr실물\evaluate_ocr.py

# 파일 없이 지표 자체만 점검
.venv\Scripts\python ocr실물\evaluate_ocr.py --demo
```

모든 이미지가 평가되지 않았을 때 실패 코드를 받고 싶으면 `--require-complete`를
붙인다. 리포트를 쓰지 않으려면 `--no-write`.

---

## 3. Ground Truth 작성 규칙

- 파일명: 이미지와 같은 stem + `.txt`
  - `KakaoTalk_20261130_203238963.jpg` → `ground_truth/KakaoTalk_20261130_203238963.txt`
- UTF-8, **보이는 줄 단위**로 작성한다.
- 수식은 OCR 결과와 같은 표기(일반 텍스트)로 적는다. LaTeX로 바꾸지 않는다.
- 문제와 풀이가 함께 있으면 **둘 다** 적는다.
- 빈 줄은 무시된다.
- 빈 파일은 평가에서 `empty_ground_truth`로 표시된다.

예시:

```text
2x + 3 = 7
2x = 4
x = 2
```

---

## 4. OCR 결과 형식

`ocr_results/<stem>.json` 또는 `<stem>.txt`. 아래 형식을 자동 인식한다.

### 4-1. 앱 `/ocr` 응답

```json
{
  "raw_text": "2x+3=7\nx=2",
  "raw_lines": [{"text": "2x+3=7"}, {"text": "x=2"}]
}
```

`raw_text`가 있으면 그것을, 없으면 `raw_lines[].text`를 줄 단위로 합친다.

### 4-2. `eval/google_vision_probe.py` 결과

`full_text` 필드를 읽는다. probe 결과 JSON을 그대로 복사해도 된다.

### 4-3. 단순 JSON / 텍스트

```json
{"text": "2x+3=7\nx=2"}
```

또는 `<stem>.txt`에 OCR 원문을 그대로 저장한다.

> 실제 OCR 실행은 **승인된 별도 절차**에서 한다. 이 하네스는 실행하지 않는다.
> API 사용량·호출 원장을 수정하지 않는다.

---

## 5. manifest와 5+5 그룹

`manifest.csv`:

```csv
image,group,ground_truth,ocr_result,note
KakaoTalk_20261130_203238963.jpg,scattered,ground_truth/KakaoTalk_20261130_203238963.txt,ocr_results/KakaoTalk_20261130_203238963.json,
```

- `group`: `scattered`(풀이가 여러 빈 공간) / `overlap`(겹침·지우기·덧쓰기)
- `--init`은 **파일명 순서 기준으로 앞 절반을 `scattered`, 뒤 절반을 `overlap`** 으로
  임시 배정한다. 실제 촬영 구성과 다르면 `group` 열만 수정하면 된다.
- `ground_truth` / `ocr_result`가 비어 있으면 stem 기준 기본 경로를 쓴다.
- manifest에 없는 이미지는 `group=unassigned`로 자동 추가된다.

---

## 6. 지표

| 지표 | 정의 |
|---|---|
| **CER** | 문자 편집 거리(치환+삭제+삽입) / 정답 문자 수 |
| **CER(공백 제외)** | 공백을 모두 제거한 뒤의 CER. 수식 OCR의 실질 내용 오류 |
| **WER** | 토큰 편집 거리 / 정답 토큰 수. 토큰은 공백 기준 |
| **EM** | 정규화 텍스트가 완전히 같으면 1 |
| **EM(공백 제외)** | 공백을 무시한 완전 일치 |

- 기본 정규화: Unicode **NFKC** + 연속 공백 축약 + 빈 줄 제거.
- **마커 마스킹(기본 ON)**: GT 초안의 `[판독불가]`, `[잘림]`, `[덧씀: ...]`는
  평가 전에 공백으로 바꾼다. GT 파일에는 표기를 그대로 보존한다. 끄려면
  `--no-mask-markers`.
- `--normalization raw`로 NFKC를 끌 수 있다.
- `--sort-lines`는 줄 순서를 무시하고 내용만 비교한다(흩어진 풀이 평가에 유용).
- `accuracy = 1 - error rate`로 함께 표시한다. OCR이 정답보다 훨씬 길면 음수가 될 수 있다.
- **macro**: 이미지별 값의 평균. **micro**: 전체 편집 거리 합 / 전체 정답 길이.
- 수식은 공백 표기가 달라도 내용이 같을 수 있으므로 **CER(공백 제외)** 를 함께 본다.

---

## 7. 산출물

`reports/<timestamp>/`

| 파일 | 내용 |
|---|---|
| `report.json` | 설정·집계·이미지별 지표·OCR/정답 원문 |
| `per_image.csv` | 이미지별 지표와 경로 (Excel에서 열기 좋게 UTF-8 BOM) |
| `report.md` | 전체/그룹/이미지별 표 + OCR·정답 원문 접기 |

콘솔에는 이미지별 CER/WER/EM과 전체 macro/micro, 그룹별 평균이 출력된다.

---

## 8. 기존 `eval/` 하네스와의 관계

| 도구 | 용도 |
|---|---|
| `eval/measure.py` | **구조화 라벨**(problem LaTeX·단계 경계·bbox·kind 등) 평가 |
| `ocr실물/evaluate_ocr.py` | **raw text** CER/WER/EM 평가 (이 문서) |
| `eval/google_vision_probe.py` | 승인된 Vision 데모 호출기. 결과 `full_text`를 이 하네스가 읽을 수 있다 |

이 하네스는 `app/` 코드를 import하지 않는다. 기존 OCR·분석 기능을 수정하지 않는다.

---

## 9. 테스트

```powershell
.venv\Scripts\python -m pytest ocr실물\tests -q
.venv\Scripts\python ocr실물\evaluate_ocr.py --demo
```

테스트는 합성 문자열과 임시 폴더만 사용한다. 실제 이미지·API·원장을 건드리지 않는다.

---

## 10. 한계

- 줄 순서가 다른 OCR은 기본(`as-is`)에서 CER/WER가 불리하다. 필요하면 `--sort-lines`.
- WER는 공백 토큰 기준이라, 공백이 거의 없는 수식에서는 CER와 비슷해진다.
- 정답 라벨은 사람이 작성해야 한다. OCR 결과를 정답으로 복사하면 평가가 무의미해진다.
- 10장은 표본이 작다. 그룹별 평균은 참고값으로 보고, 장수를 늘릴 때 같은 스크립트를 쓴다.
