# Optimization notes

## Offline benchmarks

The original and optimized versions ran on the same system using synthetic inputs. These measurements cover individual operations. End-to-end processing time also depends on the model service.

| Operation | Original | Optimized | Approximate speedup |
| --- | ---: | ---: | ---: |
| Find candidates using regular expressions (20 runs on 80 lines of text) | 1.80 s | 0.85 s | 2.1× |
| Align evidence in the Learning center (120 evidence blocks, 25 rows of 4 fields) | 0.600 s | 0.098 s | 6.1× |
| Match reference samples (60 runs with 120 samples) | 0.272 s | 0.186 s | 1.5× |

## Implementation changes

- Moving shared routes to `backend/unified/application.py` and the Excel, Word, and PDF parsers to `backend/embedded/` reduced the top-level `main.py` from about 11,500 lines to 32.
- The default regular expressions compile once. `extract_candidates()` scans the full text once instead of twice.
- Evidence alignment now normalizes blocks and rows and parses numbers before the inner loop. The scoring formula is unchanged.
- Sample searches reuse cached JSON and token sets.
- By default, document chunking no longer starts a process pool for a single CPU task.
- The XLSX parser reads one worksheet at a time to reduce peak memory use.
- The shared model gateway consolidates duplicate logic and provides the encoding and decoding functions required by the main application.

Regression checks covered the public routes, all three parser adapters, regular expression matches, candidates near anchors, the full provenance JSON, model configuration encoding and decoding, and XLSX text output. The offline checks did not contact live cloud or local models.

## September 12, 2026 — fixes after the module split

- Fixed a `NameError` in `/llm/parse` caused by a reference to `_a23_resolve_backend_engine` that the Word parser could no longer resolve.
- Restored the missing `_decode_llm_config` dependency in the Word background task's error handler.
- All three embedded parsers now import model resolution functions explicitly from the shared gateway, removing their reliance on implicit globals in `main.py`.
- Added a static regression check for undefined globals. The scan found no unresolved names in the Excel, Word, or PDF parsers.
- A `TestClient` smoke test uploaded a `.docx` file through `/upload` and submitted it to `/llm/parse`. The request returned HTTP 200 with live background model calls disabled.
