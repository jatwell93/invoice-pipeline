# Scripts

Tools for turning real supplier documents into safe, redacted fixtures. Real documents stay in `~/invoice-private/`. Nothing in `fixtures/redacted/` is ever committed, but files there are visible to the agent, so every file must pass the leak scan first.

## The workflow

1. Keep the original documents in `~/invoice-private/originals` (or any private folder).
2. Make sure `~/invoice-private/leak-deny-list.txt` lists everything private (see "The deny-list").
3. Redact: `python3 scripts/redact_pdf.py ~/invoice-private/originals fixtures/redacted/invoices`
4. Scan: `python3 scripts/leak_scan.py fixtures/redacted`
5. Look at every `[check]` file by eye, especially logos and images.

For spreadsheets (`.xlsx`, `.ods`), edit the values by hand, then run `strip_metadata.sh` (below). `redact_pdf.py` handles PDFs only.

## One-time setup

- PDF tools for the scan: `sudo apt install poppler-utils`
- Metadata tools: `sudo apt install libimage-exiftool-perl qpdf`
- Redaction library, inside the project virtual environment, run from the repo folder:

```
python3 -m venv .venv
source .venv/bin/activate
pip install pymupdf
```

Run `source .venv/bin/activate` again in each new terminal before `redact_pdf.py` or `redact_diagnose.py`. `leak_scan.py` needs no virtual environment.

## The deny-list

`~/invoice-private/leak-deny-list.txt`, one private item per line: owner and staff names, the store name and address, buyer ABN, customer account numbers, bank account numbers. Lines starting with `#` are ignored. This file stays outside the repo.

- **Matching is plain text, ignoring case.** A short entry matches everywhere it appears, including inside prices and other numbers. Do not list short or common values such as a 3-digit number. Real account numbers (6 or more digits) are safe.
- **Spelling matters.** List each spelling, for example an ABN with and without spaces.
- **Line numbers change when you edit the list.** All tools report deny-list line numbers, never the terms. If you delete or insert a line, every later number shifts, so numbers from an earlier run no longer match.
- **Duplicates differing only in capitalisation are redundant.** Matching already ignores case.

## redact_pdf.py

Deletes every deny-list term from PDFs and writes a fake value of the same shape in its place. Digits become other digits, letters become other letters of the same case, and spaces and punctuation stay, so layout and field formats are kept. A term always gets the same fake value, so a name on ten invoices becomes one consistent fake name, and no fake contains any deny-list term. It also removes metadata, hidden text, attachments, links and all annotations (notes and comments can hold private text that page-text checks never see).

```
python3 scripts/redact_pdf.py SRC_DIR DEST_DIR
```

- Uses the same deny-list as the scan. Add a line for anything you want replaced.
- Creates `~/invoice-private/redact-salt` on first run (owner-only permissions). The salt makes the fake values unguessable. Keep it in your backup so later runs give the same fakes.
- Writes a file only if no deny-list term can still be found in the result. A `[FAIL]` line means the file was not written. It shows `original` (occurrences in the source), `marked` (occurrences found and redacted) and `remaining` (occurrences left), as numbers only.
- Skips files already in the destination. To rebuild, move the old outputs out of the destination first.
- A file can be refused if its PDF structure defeats text removal. In testing, 6 of about 60 files were. For those, redact by hand in a PDF editor with a real "apply redactions" step, put the result in the source folder, and run again, or leave the file out.
- Text inside images (logos, scanned pages) is not searched. The `images` count tells you where to look.

## leak_scan.py

Checks every file under a folder (default `fixtures/redacted`) for leftover private details.

```
python3 scripts/leak_scan.py [FOLDER] [--deny-list FILE]
```

- `[FAIL]` means a deny-list term is still in the file. Fix it before showing the file to the agent. The line shows the deny-list line number, where it was found (`name`, `text` or `meta`) and how often.
- `[check]` means look by eye. It lists counts of emails, phone-like numbers, BSB-like numbers, valid ABNs and images. Fake values from `redact_pdf.py` also appear here, because a fake phone still looks like a phone. Emails and ABNs should be the supplier's or fake.
- `[ok]` means nothing found.
- The summary at the end gives file counts, total findings and which deny-list lines hit most.
- Output holds counts, deny-list line numbers and metadata field names only, so it is safe to paste into a chat.
- It checks text, file names and the free-text document properties (Title, Subject, Keywords, Author, Creator, Producer). It cannot see text inside images or inside annotations, so a passing scan is not a visual check.

## strip_metadata.sh

Copies PDFs, `.xlsx` and `.ods` files to a new folder with author, company, title and other metadata removed. Originals are never changed. Existing files in the destination are skipped.

```
scripts/strip_metadata.sh SRC_DIR DEST_DIR
```

This removes metadata only. A black box drawn over text does not remove the text underneath. To test a PDF, open it, select the boxed area and copy. If text appears, the file needs `redact_pdf.py`.

## redact_diagnose.py

For a file that `redact_pdf.py` refuses. It explains why without printing any text.

```
python3 scripts/redact_diagnose.py FILE.pdf [--lines 4,12]
python3 scripts/redact_diagnose.py FILE.pdf --try-redact
```

- The first form shows page structure (boxes, annotation kinds, font kinds) and, for each deny-list line found in the page text, whether the search can locate it.
- `--try-redact` redacts the file in memory with several removal settings and reports what remains, with the position of each leftover occurrence and shapes (`A` upper, `a` lower, `9` digit) of the text at that spot before and after.
- Output is safe to paste, but shapes reveal word lengths and capitalisation.

## Local OCR comparison

> **Parked (NU-17):** CH2 originals have native text. Do not run this comparison unless a supplier sends true scans with no usable text layer.

This is the owner-run NU-17 engine decision from PLAN.md §7. It compares the
two local OCR adapters on real CH2 PDFs. Documents that
already have a usable text layer are not eligible — they never reach the OCR
path. The command uses the production vendor packs and validation rail and
does not create, open, or update a ledger.

The existing CH2 (Clifford Hallam Healthcare Pty Ltd) pack is ready for the
comparison with `ocr_fallback` anchors for totals. This does not enable OCR
for intake. Keep the labelled image-only PDFs and the labels manifest together
in the private OCR corpus; only that directory is granted to the sandbox.

Steps 1–6 run once in a plain terminal outside the sandbox: they install
Tesseract and Poppler and download and verify the pdf-inspector offline OCR
model files (about 31 MB in total) into the owner runtime directory. Steps
7–8 run from the repository root; step 7 is a plain file copy, and step 8 is
launched from the owner's plain prompt through `agent-run`, the sandboxed
runner. Never invoke the comparison outside the sandbox. Use the Python path
shown in step 8: plain `python3` is the Homebrew build and lacks
pdf-inspector. `$HOME` is the owner's home directory.

1. Install Tesseract OCR and Poppler utilities. Expected: the packages
   install or are already current.

   ```bash
   sudo apt install tesseract-ocr poppler-utils
   ```

2. Create the OCR runtime model directory. Expected: the command returns
   the prompt without error.

   ```bash
   mkdir -p "$HOME/.local/share/ocr-runtime/models"
   ```

3. Download the pdf-inspector OCR detection model. Expected: the file is
   saved without errors.

   ```bash
   curl --fail --location --output "$HOME/.local/share/ocr-runtime/models/pp-ocrv6_small_det.onnx" https://github.com/GreatV/oar-ocr/releases/download/v0.7.0/pp-ocrv6_small_det.onnx
   ```

4. Download the recognition model. Expected: the file is saved without
   errors.

   ```bash
   curl --fail --location --output "$HOME/.local/share/ocr-runtime/models/pp-ocrv6_small_rec.onnx" https://github.com/GreatV/oar-ocr/releases/download/v0.7.0/pp-ocrv6_small_rec.onnx
   ```

5. Download the recognition dictionary. Expected: the file is saved
   without errors.

   ```bash
   curl --fail --location --output "$HOME/.local/share/ocr-runtime/models/ppocrv6_dict.txt" https://github.com/GreatV/oar-ocr/releases/download/v0.7.0/ppocrv6_dict.txt
   ```

6. Verify the three downloads against their published SHA-256 sums.
   Expected: exactly three `OK` lines — do not proceed on any mismatch.

   ```bash
   sha256sum -c <<EOF
   d73e0058b7a8086bbd57f3d10b8bcd4ff95363f67e06e2762b5e814fe9c9410e  $HOME/.local/share/ocr-runtime/models/pp-ocrv6_small_det.onnx
   5435fd747c9e0efe15a96d0b378d5bd157e9492ed8fd80edf08f30d02fa24634  $HOME/.local/share/ocr-runtime/models/pp-ocrv6_small_rec.onnx
   b5f2bfe2bdd9448429e3e82b51c789775d9b42f2403d082b00662eb77e401c5d  $HOME/.local/share/ocr-runtime/models/ppocrv6_dict.txt
   EOF
   ```

7. Copy the labels template into the private OCR corpus. Expected: the
   template is copied to `labels.json`. If prompted to overwrite an
   existing file, answer `n` to keep it. Then edit `labels.json` locally, reading the
   original invoices and never OCR output, so every row matches a real
   corpus file. The real corpus needs at least 10 image-only invoices from
   CH2, plus any credit notes or statements they send as
   images — the synthetic template's counts do not apply.

   ```bash
   cp -i fixtures/synthetic/ocr_labels.example.json "$HOME/invoice-private/ocr-corpus/labels.json"
   ```

8. Run the comparison in the sandbox. Expected: a successful sandboxed run
   prints one JSON report on stdout. `PDFIUM_LIB_PATH` and `ORT_DYLIB_PATH`
   point at the owner's existing PDFium and ONNX Runtime installs — adjust
   them if the runtime lives elsewhere.

   ```bash
   AGENT_NONO_ARGS="--read $HOME/invoice-private/ocr-corpus" agent-run env \
     PDFIUM_LIB_PATH="$HOME/.local/share/ocr-runtime/pdfium/lib/libpdfium.so" \
     ORT_DYLIB_PATH="$HOME/.local/share/ocr-runtime/onnxruntime/libonnxruntime.so.1.27.0" \
     INVOICE_OCR_MODEL_DIR="$HOME/.local/share/ocr-runtime/models" \
     "$HOME/.local/share/agent-venv/bin/python3" -m scripts.ocr_compare \
     --folder "$HOME/invoice-private/ocr-corpus" \
     --labels "$HOME/invoice-private/ocr-corpus/labels.json" \
     --adapter pipeline.ocr_tesseract:backend \
     --adapter pipeline.ocr_pdf_inspector:backend
   ```

The labels manifest lists the buyer entities and the documents to compare.
`fixtures/synthetic/ocr_labels.example.json` is a committed template with
invented values — safe to read. Use unique opaque IDs of the form `doc-1`;
do not encode supplier or invoice identifiers in them. File names are
relative to the corpus folder and must be simple basenames; only listed
files are attempted, in manifest order. `invoice` and `credit_note` rows
carry `fields`; `non_invoice` rows for statements or other decoys omit
`fields`. Money labels are signed integer cents — positive for invoices,
negative for credits — dates are `YYYY-MM-DD`, and ABNs are 11-digit
strings.

The report is JSON with positional engine IDs — `engine-1` is the first
`--adapter` (Tesseract), `engine-2` the second (pdf-inspector) — document
IDs, counts, rates, and per-document wall-clock time in milliseconds. It
does not include paths, file names, text, label values, or adapter
diagnostics.

- pdf-inspector reports one page score and repeats it onto every line, so a
  weak line can hide inside a strong page score; it has no per-line scores.
  Tesseract reports per-line scores.
- Nonzero `adapter_errors` or `unsupported_or_unreadable` means a setup or
  input problem — fix it and rerun; it is not an engine result.
- Check the run covers the intended corpus: `documents_attempted` and
  `expected_invoice_or_credit` should match the labelled set, with
  meaningful `rail_attempts` and `rail_passing`. All rejections, or a `null`
  `rail_passing_wrong_rate`, is not a win.
- Exact match counts every labelled invoice/credit field; a missing
  candidate or field is a miss. Both exact matches and `rail_passing_wrong`
  compare invoice numbers as the ledger does: ignore case, spaces and
  punctuation, but count a changed digit or missing suffix as wrong.
  Dates, ABNs and amounts must match exactly.
- Digit edits count substitutions, insertions and deletions in the original
  values' digit strings where both values have digits.
  The report includes the number of values compared and the reference digit
  count, which is the digit-edit rate denominator; insertions can make this
  rate exceed one.
- Rail rejection rates use invoice/credit rail attempts; the wrong-value
  rate uses rail-passing documents, and a mismatched kind or key field
  counts as wrong. Pre-rail failures, unsupported or unreadable inputs,
  adapter failures, and recognized non-invoice results are visible
  separately; a zero denominator produces `null`.

Apply the §7 decision rule only on this corpus with meaningful coverage: the
chosen engine needs zero `rail_passing_wrong`. If both engines pass, pick the
easier install and run, considering the size and setup effort observed
manually on the owner's machine. If neither passes, keep the documents in
exceptions for manual entry and revisit the plan. Record only the safe JSON
summary — counts, rates, and timings, no paths or content — in the PLAN.md
§7 "Result" line for NU-17.
