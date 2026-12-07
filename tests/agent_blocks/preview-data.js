// 자동 생성: node tests/agent_blocks/build-preview-data.cjs (직접 고치지 않는다)
window.AGENT_BLOCK_EXAMPLES = {
 "approval": [
  {
   "id": "ap1",
   "type": "approval",
   "v": 1,
   "number": 1,
   "module": "sample-ads-us",
   "title": "끌리메 미국 광고 예산 변경",
   "summary": "활성 캠페인 SP-Sample-Auto의 기본 일예산만 $4.00 → $5.00로 변경합니다.",
   "rows": [
    {
     "label": "캠페인",
     "value": "SP-Sample-Auto"
    },
    {
     "label": "일예산",
     "value": "$4.00 → $5.00"
    },
    {
     "label": "되돌리기",
     "value": "$4.00로 다시 변경"
    }
   ],
   "detail": "PUT /sp/campaigns\nbudget 5.0 (DAILY)\n확인할 현재값: budget 4.0, ENABLED",
   "status": "pending",
   "expires_at": "2026-12-03T22:41:00+09:00",
   "actions": [
    {
     "id": "approve",
     "label": "승인",
     "style": "primary"
    },
    {
     "id": "reject",
     "label": "취소"
    }
   ],
   "fallback": "변경 승인 요청 #1 · 끌리메 미국 광고 예산 변경: 일예산 $4.00 → $5.00. 실행하려면 `승인 1`, 취소하려면 `취소 1`을 보내 주세요."
  }
 ],
 "choice": [
  {
   "id": "ch1",
   "type": "choice",
   "v": 1,
   "question": "일본 선크림 재고, 어떻게 할까요?",
   "options": [
    {
     "id": "air",
     "label": "항공으로 500개 긴급 입고",
     "effect": "6일 뒤 입고 · 운송비 약 38만원 추가",
     "recommended": true
    },
    {
     "id": "ads",
     "label": "광고 예산 30% 줄여 버티기",
     "effect": "판매 속도를 늦춰 약 17일분으로 연장"
    },
    {
     "id": "keep",
     "label": "그대로 두기",
     "effect": "12일 뒤 품절 예상"
    }
   ],
   "submit_label": "이대로 진행",
   "free_text": true,
   "status": "open",
   "fallback": "일본 선크림 재고, 어떻게 할까요? 1) 항공으로 500개 긴급 입고(추천) 2) 광고 예산 30% 줄여 버티기 3) 그대로 두기"
  },
  {
   "id": "ch3",
   "type": "choice",
   "v": 1,
   "question": "이번 주에 어떤 보고서를 준비할까요?",
   "options": [
    {
     "id": "stock",
     "label": "재고 현황"
    },
    {
     "id": "sales",
     "label": "판매 추이"
    }
   ],
   "multiple": true,
   "free_text": true,
   "status": "answered",
   "selected": [
    "stock"
   ],
   "text": "지난주와 비교해 주세요.",
   "fallback": "선택함 · 재고 현황 · 직접 입력: 지난주와 비교해 주세요."
  }
 ],
 "form": [
  {
   "id": "fm1",
   "type": "form",
   "v": 1,
   "title": "선크림 발주 정보",
   "fields": [
    {
     "id": "qty",
     "label": "수량",
     "kind": "number",
     "value": 500,
     "min": 100,
     "max": 2000,
     "unit": "개",
     "required": true
    },
    {
     "id": "way",
     "label": "입고 방식",
     "kind": "select",
     "value": "air",
     "options": [
      {
       "id": "air",
       "label": "항공"
      },
      {
       "id": "sea",
       "label": "해상"
      }
     ]
    },
    {
     "id": "date",
     "label": "희망 입고일",
     "kind": "date",
     "value": "2026-12-08",
     "required": true
    },
    {
     "id": "budget",
     "label": "일예산",
     "kind": "slider",
     "value": 5,
     "min": 4,
     "max": 10,
     "step": 0.5,
     "unit": "$"
    }
   ],
   "submit_label": "보내기",
   "status": "open",
   "fallback": "발주서를 만들려면 수량(100~2,000개), 입고 방식(항공/해상), 희망 입고일을 알려 주세요."
  }
 ],
 "list_tasks_draft_receipt": [
  {
   "id": "ls1",
   "type": "list",
   "v": 1,
   "title": "답이 필요한 메일 3건",
   "items": [
    {
     "id": "m1",
     "title": "아마존 재팬",
     "subtitle": "광고 정책 확인 요청",
     "actions": [
      {
       "id": "draft",
       "label": "초안 보기"
      }
     ]
    },
    {
     "id": "m2",
     "title": "물류사",
     "subtitle": "12월 입고 일정 문의",
     "actions": [
      {
       "id": "draft",
       "label": "초안 보기"
      }
     ]
    },
    {
     "id": "m3",
     "title": "세무사",
     "subtitle": "11월 증빙 요청",
     "actions": [
      {
       "id": "draft",
       "label": "초안 보기"
      }
     ]
    }
   ],
   "fallback": "답이 필요한 메일 3건: 아마존 재팬(광고 정책 확인), 물류사(12월 입고 일정), 세무사(11월 증빙)"
  },
  {
   "id": "tk1",
   "type": "tasks",
   "v": 1,
   "title": "할 일",
   "items": [
    {
     "id": "t1",
     "title": "세무사에 11월 자료 보내기",
     "note": "뷰링크 · 원이가 메일에서 찾음",
     "due": "2026-12-05",
     "done": false
    }
   ],
   "fallback": "할 일: 세무사에 11월 자료 보내기(기한 12월 5일)"
  },
  {
   "id": "dr1",
   "type": "draft",
   "v": 1,
   "title": "보내기 전 확인",
   "channel": "mail",
   "to": "물류사 담당자",
   "subject": "12월 입고 일정 회신",
   "body": "안녕하세요. 12월 8일 화요일 오전 입고로 진행 부탁드립니다. 수량은 500개입니다.",
   "status": "pending",
   "actions": [
    {
     "id": "send",
     "label": "보내기",
     "style": "primary"
    },
    {
     "id": "discard",
     "label": "버리기"
    }
   ],
   "fallback": "보낼 메일 초안(물류사 담당자, 12월 입고 일정 회신): 안녕하세요. 12월 8일 화요일 오전 입고로 진행 부탁드립니다. 수량은 500개입니다. 보내려면 '보내', 버리려면 '버려'라고 답해 주세요."
  },
  {
   "id": "rc1",
   "type": "receipt",
   "v": 1,
   "title": "끌리메 미국 광고 예산 변경",
   "state": "ok",
   "rows": [
    {
     "label": "적용 값",
     "value": "일예산 $5.00"
    },
    {
     "label": "확인",
     "value": "변경 후 다시 조회해 일치"
    },
    {
     "label": "승인",
     "value": "라이언 · 오후 8:42"
    }
   ],
   "detail": "PUT /sp/campaigns\nbudget 5.0 (DAILY)",
   "fallback": "실행 완료: 끌리메 미국 일예산 $5.00 적용 확인"
  }
 ],
 "media": [
  {
   "id": "md1",
   "type": "media",
   "v": 1,
   "title": "광고 소재 시안",
   "kind": "image",
   "url": "https://example.com/creative.png",
   "alt": "선크림 광고 소재 시안: 바다 배경의 제품 사진",
   "caption": "1번 시안",
   "fallback": "광고 소재 시안: https://example.com/creative.png"
  },
  {
   "id": "md2",
   "type": "media",
   "v": 1,
   "kind": "video",
   "url": "https://example.com/preview.mp4",
   "alt": "15초 광고 영상 시사본",
   "fallback": "광고 영상 시사본: https://example.com/preview.mp4"
  },
  {
   "id": "md3",
   "type": "media",
   "v": 1,
   "kind": "audio",
   "url": "https://example.com/summary.m4a",
   "alt": "오늘 요약 음성",
   "fallback": "오늘 요약 음성: https://example.com/summary.m4a"
  },
  {
   "id": "md4",
   "type": "media",
   "v": 1,
   "kind": "image",
   "url": "http://example.com/plain.png",
   "alt": "https가 아닌 주소의 그림",
   "fallback": "그림: http://example.com/plain.png"
  }
 ],
 "progress": [
  {
   "id": "pg1",
   "type": "progress",
   "v": 1,
   "title": "지난주 광고 성과 정리",
   "steps": [
    {
     "label": "광고 데이터 조회",
     "state": "done"
    },
    {
     "label": "판매 데이터와 맞춰 보기",
     "state": "now"
    },
    {
     "label": "성과 계산",
     "state": "todo"
    },
    {
     "label": "보고서 작성",
     "state": "todo"
    }
   ],
   "status": "running",
   "can_stop": true,
   "fallback": "진행 중(2/4): 판매 데이터와 맞춰 보기"
  },
  {
   "id": "pg2",
   "type": "progress",
   "v": 1,
   "title": "선크림 500개 · 항공",
   "steps": [
    {
     "label": "발주 확정",
     "state": "done",
     "note": "12월 1일"
    },
    {
     "label": "생산 완료",
     "state": "done",
     "note": "12월 3일"
    },
    {
     "label": "선적 중",
     "state": "now"
    },
    {
     "label": "통관",
     "state": "todo"
    },
    {
     "label": "창고 입고",
     "state": "todo"
    }
   ],
   "status": "tracking",
   "eta": "입고 예정 12월 8일",
   "fallback": "발주 추적: 선적 중(3/5), 입고 예정 12월 8일"
  }
 ],
 "table_chart_metric": [
  {
   "id": "mt1",
   "type": "metric",
   "v": 1,
   "title": "어제 매출",
   "items": [
    {
     "label": "매출",
     "value": "775만원",
     "delta": "+6.2%",
     "trend": "up",
     "good": true,
     "primary": true
    },
    {
     "label": "주문",
     "value": "214건"
    },
    {
     "label": "광고비",
     "value": "96만원"
    },
    {
     "label": "광고 효율",
     "value": "8.1배"
    }
   ],
   "fallback": "어제 매출 775만원(+6.2%), 주문 214건, 광고비 96만원, 광고 효율 8.1배"
  },
  {
   "id": "tb1",
   "type": "table",
   "v": 1,
   "title": "어제 채널별 매출",
   "columns": [
    {
     "key": "ch",
     "label": "채널"
    },
    {
     "key": "sales",
     "label": "매출",
     "align": "right",
     "format": "number",
     "unit": "만원"
    },
    {
     "key": "d",
     "label": "전일 대비",
     "align": "right",
     "format": "delta"
    }
   ],
   "rows": [
    {
     "ch": "쿠팡",
     "sales": 412,
     "d": 0.08
    },
    {
     "ch": "네이버",
     "sales": 268,
     "d": -0.03
    },
    {
     "ch": "자사몰",
     "sales": 95,
     "d": 0.12
    }
   ],
   "fallback": "쿠팡 412만원(+8%), 네이버 268만원(-3%), 자사몰 95만원(+12%)"
  },
  {
   "id": "ct1",
   "type": "chart",
   "v": 1,
   "title": "채널별 매출",
   "kind": "bar",
   "labels": [
    "쿠팡",
    "네이버",
    "자사몰"
   ],
   "series": [
    {
     "name": "매출",
     "values": [
      412,
      268,
      95
     ]
    }
   ],
   "unit": "만원",
   "fallback": "채널별 매출: 쿠팡 412, 네이버 268, 자사몰 95(만원)"
  }
 ],
 "tabs_media": [
  {
   "id": "tbs1",
   "type": "tabs",
   "v": 1,
   "title": "국가별 광고 성과",
   "tabs": [
    {
     "id": "jp",
     "label": "일본",
     "blocks": [
      {
       "id": "mjp",
       "type": "metric",
       "v": 1,
       "items": [
        {
         "label": "광고비",
         "value": "¥41,200"
        },
        {
         "label": "매출",
         "value": "¥318,000"
        },
        {
         "label": "효율",
         "value": "7.7배"
        }
       ],
       "fallback": "일본: 광고비 ¥41,200, 매출 ¥318,000, 효율 7.7배"
      }
     ]
    },
    {
     "id": "us",
     "label": "미국",
     "blocks": [
      {
       "id": "mus",
       "type": "metric",
       "v": 1,
       "items": [
        {
         "label": "광고비",
         "value": "$386"
        },
        {
         "label": "매출",
         "value": "$2,140"
        },
        {
         "label": "효율",
         "value": "5.5배"
        }
       ],
       "fallback": "미국: 광고비 $386, 매출 $2,140, 효율 5.5배"
      }
     ]
    }
   ],
   "fallback": "국가별 광고 성과 — 일본: 광고비 ¥41,200, 매출 ¥318,000, 효율 7.7배 / 미국: 광고비 $386, 매출 $2,140, 효율 5.5배"
  }
 ],
 "statuses": [
  {
   "id": "ap2",
   "type": "approval",
   "v": 1,
   "number": 2,
   "title": "예시 캠페인 예산 변경",
   "rows": [
    {
     "label": "일예산",
     "value": "$4.00 → $5.00"
    }
   ],
   "status": "approved",
   "actions": [],
   "fallback": "변경 승인 요청 #2: 승인됨, 실행 중"
  },
  {
   "id": "ap3",
   "type": "approval",
   "v": 1,
   "number": 3,
   "title": "예시 캠페인 예산 변경",
   "rows": [
    {
     "label": "일예산",
     "value": "$4.00 → $5.00"
    }
   ],
   "status": "done",
   "result": "일예산 $5.00 적용 확인",
   "actions": [],
   "fallback": "변경 승인 요청 #3: 완료"
  },
  {
   "id": "ap4",
   "type": "approval",
   "v": 1,
   "number": 4,
   "title": "예시 캠페인 예산 변경",
   "rows": [],
   "status": "rejected",
   "actions": [],
   "fallback": "변경 승인 요청 #4: 취소함"
  },
  {
   "id": "ap5",
   "type": "approval",
   "v": 1,
   "number": 5,
   "title": "예시 캠페인 예산 변경",
   "rows": [],
   "status": "expired",
   "actions": [],
   "fallback": "변경 승인 요청 #5: 만료됨"
  },
  {
   "id": "ap6",
   "type": "approval",
   "v": 1,
   "number": 6,
   "title": "예시 캠페인 예산 변경",
   "rows": [],
   "status": "superseded",
   "actions": [],
   "fallback": "변경 승인 요청 #6: 새 요청으로 대체됨"
  },
  {
   "id": "ap7",
   "type": "approval",
   "v": 1,
   "number": 7,
   "title": "예시 캠페인 예산 변경",
   "rows": [],
   "status": "failed",
   "result": "현재값이 달라 변경하지 않았습니다",
   "actions": [],
   "fallback": "변경 승인 요청 #7: 실패"
  },
  {
   "id": "ap8",
   "type": "approval",
   "v": 1,
   "number": 8,
   "title": "예시 캠페인 예산 변경",
   "rows": [],
   "status": "unavailable",
   "result": "PC 화면이 잠겨 있어 지금은 실행할 수 없어요",
   "actions": [],
   "fallback": "변경 승인 요청 #8: 지금은 실행할 수 없음"
  },
  {
   "id": "dr2",
   "type": "draft",
   "v": 1,
   "channel": "slack",
   "to": "#예시-채널",
   "body": "내일 오전 입고로 진행합니다.",
   "status": "sent",
   "actions": [],
   "fallback": "보낸 글: 내일 오전 입고로 진행합니다."
  },
  {
   "id": "dr3",
   "type": "draft",
   "v": 1,
   "channel": "mail",
   "to": "예시 담당자",
   "subject": "일정 회신",
   "body": "내일 오전 입고로 진행합니다.",
   "status": "discarded",
   "actions": [],
   "fallback": "버린 초안"
  },
  {
   "id": "pg3",
   "type": "progress",
   "v": 1,
   "title": "주간 보고서",
   "steps": [
    {
     "label": "자료 조회",
     "state": "done"
    },
    {
     "label": "계산",
     "state": "error",
     "note": "자료가 비어 있음"
    },
    {
     "label": "작성",
     "state": "todo"
    }
   ],
   "status": "failed",
   "fallback": "주간 보고서: 계산 단계에서 실패"
  },
  {
   "id": "pg4",
   "type": "progress",
   "v": 1,
   "title": "주간 보고서",
   "steps": [
    {
     "label": "자료 조회",
     "state": "done"
    },
    {
     "label": "계산",
     "state": "now"
    }
   ],
   "status": "stopped",
   "fallback": "주간 보고서: 중지함"
  },
  {
   "id": "rc2",
   "type": "receipt",
   "v": 1,
   "title": "예시 캠페인 예산 변경",
   "state": "unknown",
   "note": "변경 후 조회가 실패해 반영 여부를 확인하지 못했습니다.",
   "fallback": "결과 확인 필요: 예시 캠페인 예산 변경"
  }
 ],
 "inputs": [
  {
   "id": "ch2",
   "type": "choice",
   "v": 1,
   "title": "대상 상품 고르기",
   "question": "어느 상품에 적용할까요?",
   "multiple": true,
   "min": 1,
   "max": 3,
   "searchable": true,
   "options": [
    {
     "id": "p1",
     "label": "스포츠 선크림"
    },
    {
     "id": "p2",
     "label": "선스틱"
    },
    {
     "id": "p3",
     "label": "톤업 선쿠션"
    },
    {
     "id": "p4",
     "label": "태닝오일"
    },
    {
     "id": "p5",
     "label": "데일리 선크림"
    }
   ],
   "selected": [
    "p1",
    "p3"
   ],
   "submit_label": "이 상품에 적용",
   "status": "open",
   "fallback": "어느 상품에 적용할까요? 스포츠 선크림, 선스틱, 톤업 선쿠션, 태닝오일, 데일리 선크림 중에서 골라 주세요."
  },
  {
   "id": "ch3",
   "type": "choice",
   "v": 1,
   "question": "입고 방식은요?",
   "options": [
    {
     "id": "air",
     "label": "항공"
    },
    {
     "id": "sea",
     "label": "해상"
    }
   ],
   "status": "answered",
   "selected": [
    "air"
   ],
   "fallback": "입고 방식: 항공을 골랐습니다."
  },
  {
   "id": "fm2",
   "type": "form",
   "v": 1,
   "title": "행사 등록 정보",
   "status": "open",
   "submit_label": "등록 요청",
   "fields": [
    {
     "id": "name",
     "label": "행사 이름",
     "kind": "text",
     "required": true,
     "min_length": 2,
     "max_length": 10,
     "placeholder": "예: 연말 기획전"
    },
    {
     "id": "code",
     "label": "행사 코드",
     "kind": "text",
     "pattern": "[A-Z]{2}-\\d{3}",
     "error": "AB-123 모양으로 적어 주세요.",
     "hint": "영문 대문자 2자, 줄표, 숫자 3자"
    },
    {
     "id": "memo",
     "label": "메모",
     "kind": "longtext",
     "max_length": 200
    },
    {
     "id": "qty",
     "label": "수량",
     "kind": "number",
     "value": 50,
     "min": 100,
     "max": 2000,
     "unit": "개",
     "required": true
    },
    {
     "id": "day",
     "label": "시작일",
     "kind": "date",
     "required": true
    },
    {
     "id": "open_at",
     "label": "여는 시각",
     "kind": "time",
     "value": "10:00"
    },
    {
     "id": "close_at",
     "label": "닫는 때",
     "kind": "datetime"
    },
    {
     "id": "channel",
     "label": "채널",
     "kind": "select",
     "required": true,
     "options": [
      {
       "id": "own",
       "label": "자사몰"
      },
      {
       "id": "market",
       "label": "오픈마켓"
      }
     ]
    },
    {
     "id": "agree",
     "label": "가격을 확인했습니다",
     "kind": "checkbox",
     "required": true
    },
    {
     "id": "rate",
     "label": "할인율",
     "kind": "slider",
     "value": 15,
     "min": 5,
     "max": 40,
     "step": 5,
     "unit": "%"
    }
   ],
   "fallback": "행사 이름, 수량(100~2,000개), 시작일, 채널, 할인율을 알려 주세요."
  },
  {
   "id": "fm3",
   "type": "form",
   "v": 1,
   "title": "선크림 발주 정보",
   "status": "submitted",
   "values": {
    "qty": 500,
    "way": "air"
   },
   "fields": [
    {
     "id": "qty",
     "label": "수량",
     "kind": "number",
     "unit": "개"
    },
    {
     "id": "way",
     "label": "입고 방식",
     "kind": "select",
     "options": [
      {
       "id": "air",
       "label": "항공"
      },
      {
       "id": "sea",
       "label": "해상"
      }
     ]
    }
   ],
   "fallback": "발주 정보: 500개, 항공"
  },
  {
   "id": "tk2",
   "type": "tasks",
   "v": 1,
   "items": [
    {
     "id": "t1",
     "title": "견적서 받기",
     "done": true
    },
    {
     "id": "t2",
     "title": "입고 일정 확정",
     "due": "이번 주 금요일",
     "done": false
    }
   ],
   "fallback": "할 일: 견적서 받기(완료), 입고 일정 확정(이번 주 금요일)"
  }
 ],
 "data": [
  {
   "id": "tb2",
   "type": "table",
   "v": 1,
   "title": "상품별 재고",
   "columns": [
    {
     "key": "name",
     "label": "상품"
    },
    {
     "key": "price",
     "label": "판매가",
     "format": "currency",
     "unit": "원"
    },
    {
     "key": "usd",
     "label": "달러가",
     "format": "currency",
     "unit": "$"
    },
    {
     "key": "share",
     "label": "비중",
     "format": "percent"
    },
    {
     "key": "diff",
     "label": "증감",
     "format": "delta",
     "unit": "개"
    },
    {
     "key": "due",
     "label": "입고일",
     "format": "date",
     "align": "center"
    }
   ],
   "rows": [
    {
     "name": "스포츠 선크림",
     "price": 18900,
     "usd": 13.5,
     "share": 0.425,
     "diff": 120,
     "due": "2026-12-08"
    },
    {
     "name": "선스틱",
     "price": 15000,
     "usd": 10.9,
     "share": 0.31,
     "diff": -40,
     "due": "2027-01-15"
    },
    {
     "name": "태닝오일",
     "price": null,
     "usd": 9,
     "share": 0.265,
     "diff": 0,
     "due": "미정"
    }
   ],
   "row_actions": [
    {
     "id": "reorder",
     "label": "재발주",
     "confirm": "이 상품을 재발주할까요?"
    },
    {
     "id": "hold",
     "label": "보류",
     "style": "danger"
    }
   ],
   "note": "예시 숫자입니다.",
   "fallback": "상품별 재고: 스포츠 선크림, 선스틱, 태닝오일"
  },
  {
   "id": "ct2",
   "type": "chart",
   "v": 1,
   "title": "주간 매출 추이",
   "kind": "line",
   "labels": [
    "월",
    "화",
    "수",
    "목",
    "금",
    "토",
    "일"
   ],
   "series": [
    {
     "name": "이번 주",
     "values": [
      310,
      290,
      355,
      402,
      388,
      451,
      430
     ]
    },
    {
     "name": "지난주",
     "values": [
      280,
      300,
      310,
      350,
      372,
      390,
      401
     ]
    }
   ],
   "unit": "만원",
   "fallback": "주간 매출 추이: 이번 주가 지난주보다 높습니다."
  },
  {
   "id": "ct3",
   "type": "chart",
   "v": 1,
   "title": "광고비 추이",
   "kind": "area",
   "labels": [
    "1주",
    "2주",
    "3주",
    "4주"
   ],
   "series": [
    {
     "name": "광고비",
     "values": [
      82,
      96,
      91,
      104
     ]
    }
   ],
   "unit": "만원",
   "note": "예시 숫자입니다.",
   "fallback": "광고비 추이: 82, 96, 91, 104(만원)"
  },
  {
   "id": "ct4",
   "type": "chart",
   "v": 1,
   "title": "채널 비중",
   "kind": "pie",
   "labels": [
    "쿠팡",
    "네이버",
    "자사몰"
   ],
   "series": [
    {
     "name": "매출",
     "values": [
      412,
      268,
      95
     ]
    }
   ],
   "unit": "만원",
   "fallback": "채널 비중: 쿠팡 412, 네이버 268, 자사몰 95(만원)"
  },
  {
   "id": "ct5",
   "type": "chart",
   "v": 1,
   "title": "채널별 매출과 광고비",
   "kind": "bar",
   "labels": [
    "쿠팡",
    "네이버"
   ],
   "series": [
    {
     "name": "매출",
     "values": [
      412,
      268
     ]
    },
    {
     "name": "광고비",
     "values": [
      51,
      33
     ]
    }
   ],
   "unit": "만원",
   "fallback": "채널별 매출과 광고비"
  },
  {
   "id": "mt2",
   "type": "metric",
   "v": 1,
   "items": [
    {
     "label": "반품",
     "value": "12건",
     "delta": "+3건",
     "trend": "up",
     "good": false
    },
    {
     "label": "문의",
     "value": "31건",
     "delta": "-4건",
     "trend": "down",
     "good": true
    }
   ],
   "note": "어제 기준",
   "fallback": "반품 12건(+3건), 문의 31건(-4건)"
  },
  {
   "id": "ls2",
   "type": "list",
   "v": 1,
   "title": "참고 문서",
   "items": [
    {
     "id": "d1",
     "title": "행사 운영 안내",
     "subtitle": "2쪽 요약",
     "meta": "오늘 갱신",
     "url": "https://example.com/guide"
    },
    {
     "id": "d2",
     "title": "안전하지 않은 주소는 글로만",
     "url": "javascript:alert(1)"
    }
   ],
   "fallback": "참고 문서: 행사 운영 안내"
  }
 ]
};
