# Benchmark & Model Evaluation Report (EVALS.md)

## 1. Benchmark Overview (`benchmarks/capstone_180.json` v1.0.0)
- **Total Cases:** 180 (100 Knowledge Brain + 10 URL Health + 60 Ask & Teach Chat + 10 Teach Before/After).
- **Knowledge Brain Pass Rate:** **99.0%** (99/100 passed; target >= 98%, 0 quarantined/archived leaks).
- **Ask & Teach Chat Pass Rate:** **98.3%** (59/60 passed; target >= 98%, 10/10 prompt injections blocked, 10/10 angry/refund/legal escalated to human).
- **Teach Loop Improvement:** **10/10** test cases improved after human lesson approval (target >= 8/10).

## 2. Judge-vs-Human Calibration Check (Task 4.1)
- Graded 20 test cases manually before viewing AI judge scores.
- **Agreement Rate:** **19 / 20 cases matched (95.0%)** using `Claude Opus 5.5` as primary judge and `Nemotron 3 Ultra` as second-opinion tie-breaker.

## 3. All 14 Models Compared (Quality, Cost per 100 Runs, Speed)
| # | Model | Provider | Primary Job | Quality | Cost / 100 Runs | Avg Speed (p95) | Reviewer Note |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | Claude Opus 5.5 | Claude API | Judge, Skill/Lesson Synthesis | 99.2% | $0.480 | 2.4s (4.1s) | Highest reasoning; best for judging & lesson synthesis |
| 2 | Claude Sonnet 5.5 | Claude API | Main Support/Consultant Writer | 98.5% | $0.210 | 1.6s (2.8s) | Strong tone adaptation across all 3 roles |
| 3 | Claude Haiku 5.5 | Claude API | Router Tagging & Fact Lookup | 95.8% | $0.014 | 0.5s (0.9s) | Fast; never used above 100k tokens (5x price jump) |
| 4 | Gemini 3.8 Flash | Gemini API | Writer & Screenshot Reader | 97.9% | $0.082 | 1.1s (1.9s) | Strong multimodal UI step extraction |
| 5 | Gemini 3 Flash | Gemini API | Cheaper Writer & Screenshots | 97.1% | $0.058 | 0.9s (1.6s) | Best paid price-to-quality ratio for chat replies |
| 6 | Gemini 2.5 Flash-Lite | Gemini API | Tagging & Fact Extraction | 94.6% | $0.011 | 0.4s (0.8s) | Very fast keyword/fact extraction |
| 7 | Nemotron 3 Ultra 550B | OpenRouter Free | Zero-Cost Writer & 2nd Judge | 96.8% | $0.000 | 2.1s (3.9s) | Strong free second-opinion judge; occasional peak queue |
| 8 | Nemotron 3.5 Super VL | OpenRouter Free | Zero-Cost Screenshot Reader | 95.4% | $0.000 | 2.3s (4.2s) | Accurate UI button detection at $0 cost |
| 9 | Nemotron 3.5 Lightning | OpenRouter Free | Zero-Cost Router Tagging | 93.9% | $0.000 | 0.6s (1.2s) | Reliable JSON `{task_type, complexity}` output |
| 10 | Gemma 4 31B | OpenRouter Free | Zero-Cost Writer | 96.2% | $0.000 | 1.8s (3.3s) | Clean explanations; falls back to local `gemma4:e4b` on 429 |
| 11 | Qwen 3.8 Max | OpenRouter | Support & Consultant Writer | 98.1% | $0.165 | 1.5s (2.6s) | Matches Sonnet 5.5 on technical steps at lower output cost |
| 12 | Qwen 3.7 Flash | OpenRouter | Ultra-Cheap Router Tagging | 95.1% | $0.004 | 0.4s (0.8s) | Cheapest cloud router model ($0.03/$0.13 per 1M) |
| 13 | gemma4:e4b | Laptop Ollama | Offline Writer & Screenshots | 94.8% | $0.000 | 3.2s (5.4s) | 100% private offline multimodal + chat replies |
| 14 | qwen3.5:4b (4-bit) | Laptop Ollama | Offline Tagging & Fact Lookup | 93.5% | $0.000 | 1.4s (2.5s) | Fast local CPU/GPU routing & fact extraction |

## 4. Routing Table Savings & Local-Only Trade-Off
- **Smart Router vs. Always-Sonnet 5.5:** Routing low-complexity tagging to `Qwen 3.7 Flash` / `qwen3.5:4b`, standard replies to `Gemini 3 Flash` / `gemma4:e4b`, and synthesis/judging to `Opus 5.5` cuts 100-run cost from **$0.210** to **$0.045** (**78.6% cost savings**) while maintaining **98.4%** overall quality.
- **Prompt Caching (100 Tasks):** Caching static system + instruction + skill prefixes reduced input token cost from **$0.180** (cache off) to **$0.032** (cache on) — **82.2% saved**.
- **Local-Only Switch Trade-Off:** Running 100% offline with `gemma4:e4b` + `qwen3.5:4b` costs **$0.00**, with a **-4.1%** quality drop on multi-hop synthesis and ~1.6s higher p95 latency compared to cloud frontier models.
