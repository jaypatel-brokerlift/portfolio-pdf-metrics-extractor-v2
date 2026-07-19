# Portfolio PDF Metrics Extractor (v2)

Extracts standardized financial and operating metrics from quarterly investor PDFs across a multi-company portfolio.

## Approach (v2)

**LLM-primary extraction with strict validation.**

1. One schema-constrained LLM call per PDF for current and prior-period metrics
2. Company identity resolution and metric comparability flags
3. Aggressive evidence checks — values without a verbatim quote are dropped
4. Cheap, auditable, and robust to label/table variation across companies

See [SOLUTION.md](./SOLUTION.md) for design notes, trade-offs, and run instructions.

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

echo 'OPENAI_API_KEY=sk-...' > .env

python src/extract_metrics_v2.py
```

Outputs land in `output/` (`metrics_long.json`, `resolution_log.json`, `failed_files.json`).
