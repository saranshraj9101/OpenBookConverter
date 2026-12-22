# BookConverter

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white) ![License](https://img.shields.io/badge/license-MIT-green) ![Status](https://img.shields.io/badge/status-beta-orange)

High-speed local PDF/book-to-Markdown conversion with native text extraction, automatic OCR fallback, image extraction, retries, verification, and resume support.

![Architecture](docs/architecture.svg)

Local PDF/Markdown-to-Markdown conversion workspace. Originals are read-only inputs; outputs go to `C:\BookConverter\output`.

## Current corpus assessment

- 20 PDFs, 11,662 PDF pages, ~0.42 GiB total source files
- 7,726 pages contain extractable text; 3,936 pages are scan-like (~33.8%)
- Local hardware observed: i9-13900H/20 logical CPUs, 31.6 GiB RAM, RTX 3000 Ada Laptop GPU (~4 GiB reported VRAM)
- The requested “12,000 books in 2–3 hours” target cannot apply to this corpus: it contains 40 files, not 12,000 books. A full run must be benchmarked and extrapolated from page throughput.

## Safety and reliability

The runner never writes to the source directory. Each page is checkpointed in a SQLite manifest, writes are atomic, and failed pages are retried. Verification records extracted character count, image count, and a page hash. OCR is only attempted when native extraction is below the configured threshold and an OCR command is explicitly configured.

## Usage

```powershell
python C:\BookConverter\bookconvert.py inventory --source 'D:\45 EXAMS -ADVANCED\AIMA'
python C:\BookConverter\bookconvert.py convert --source 'D:\45 EXAMS -ADVANCED\AIMA' --output 'C:\BookConverter\output' --workers 8
```

### OCR mode

Set the OCR service credentials in the environment; never commit them to the repository:

```powershell
$env:MAGICEYE_API_KEY="your-key"
$env:MAGICEYE_BASE_URL="https://pravahai.aicte-india.org/magiceye/api/v1"
python C:\BookConverter\bookconvert.py convert --source 'D:\books' --output 'D:\books\Exam Books Organize\MD' --workers 16 --ocr --ocr-engine magiceye
```

### Pipeline

```mermaid
flowchart LR
  A[PDF corpus] --> B[Page classifier]
  B -->|digital| C[PyMuPDF]
  B -->|scanned| D[MagicEye OCR]
  C --> E[Markdown + images]
  D --> E
  E --> F[SQLite manifest]
  F --> G[Verification / resume / retries]
```

## Project structure

```text
bookconvert.py       # conversion engine and CLI
requirements.txt     # Python dependencies
setup.ps1            # Windows environment setup
docs/architecture.svg
```

The first conversion run should be treated as a benchmark/warm-up. Do not call the result lossless without reviewing the verification report and sampling rendered pages.
