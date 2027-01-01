# Invoice Pipeline Plan

**Updated:** 1 January 2027
**Development workflow:** All work runs through t3code.
**Current milestone:** Step 8c is closed after the CH2 owner check. Step 9a covers backup and verified restore. The live disk test (NU-18) follows merge and blocks go-live. OCR comparison (NU-17) and enablement (8d) remain parked. Intake OCR stays disabled.

---

## 1. What changed and why

Three findings since rev. 2 collapse most of the original design's cost:

1. **Supplier documents are born-digital.** All four sample PDFs carry a clean text layer (SAP NetWeaver, Create!form, Telerik producers). The OCR-engine question that drove the Azure DI vs Gemini bake-off mostly evaporates — text extraction is local, free and deterministic. A working spike already extracts every key field from all four samples and the monthly Fred report, with a validation rail that self-checks its own parse.
2. **Extraction is a vendor-template problem, not an engine problem.** The supplier set is bounded (~50 suppliers; big-3 wholesalers = most volume). Per-vendor regex/parser maps ("vendor packs") are auditable data files, not code. A cheap LLM call covers template misses and new suppliers while packs accrete.
3. **Keep orchestration local.** A single Python service replaces n8n and the cloud extraction stack.

**Operating constraints (owner-confirmed):**
- One owner, one machine, one entity per store. The owner is non-technical: day-to-day use must be "open a file / send an email", with no commands.
- The owner deferred email delivery of alerts and the daily digest. Step 9b will show both locally.
- Xero integration is later, not in scope. Dext may be replaced; the pay-run copies its layout only for familiarity.
- Real supplier documents stay out of git. Redacted real-layout fixtures stay out of git too: they live in `fixtures/redacted/` on the owner's machine and are excluded from Step 9a backup pending Step 9c. Synthetic fixtures contain no real document content and are committed so CI can defend the core behaviour.

## 2. Target architecture (single Python service)

This section describes the target. See §8 for what is implemented and §13 for owner sign-off. The LLM fallback is a stub. The owner-run OCR comparison is parked. Intake OCR and alert delivery are not enabled.

```
watched folder (v1 dev) / invoices mailbox (IMAP poll, every N min)
        │
        ▼
Processing log (sqlite: msg+attachment id, file hash → state; idempotent)
 states: discovered → archived → ledgered | non_ledger | exception   (retryable_failure = in flight, retried)
        │
        ▼
pdf-inspector  →  pdf_type flag + markdown text
   (text layer usable → continue; "mixed" with usable text → continue, flagged;
    no usable text layer → local OCR stage, §2 OCR; ODS/XLSX → table parser)
        │
        ▼
Keyword rules (line-anchored) → doc class      [v1.1: Laya runs in shadow, §7]
 ledger classes:  invoice · credit_note · statement · fred_report
 never-ledger:    remittance · reminder · proforma · payment_evidence · other
 flags: link_fetch · body_only → review queue, not built yet
        │
        ▼
Vendor match (sender addr + ABN + aliases) → vendor pack (JSON: field anchors + regexes)
        │                                    └── no pack / field miss → LLM fallback
        ▼                                        (Gemini flash, regional) → still bad → review
Deterministic extraction → typed fields (Decimal / integer cents only)
        │
        ▼
Entity match (bill-to ABN / name → store)
        │
        ▼
Validation rail: ABN checksum · supplier GST≈10% or zero with ex=inc,
or item-proven on opted-in CH2 native invoices · ex+gst=inc ·
credit sign+ref · date sanity ·
business-key dedup: entity + supplier + normalised invoice number
(same key with a changed total → exception; tolerate Fred's "-2" multi-part suffixes)
        │
        ├── fail → Exceptions (owner review) + local notice (9b, email deferred)
        ▼
Ledger (sqlite, source of truth) → generated xlsx views + document archive
```

**Supplier GST rule (owner-approved 2026-12-27):** The simple rule accepts non-zero GST within $0.03 of 10% of the ex-GST amount. For a wholly GST-free invoice, GST must be exactly zero and the ex-GST amount must equal the total exactly. The separate $0.02 total tolerance does not relax that equality. Missing GST fails validation. Only the native CH2 pack can supply zero for blank columns: a zero rebate followed by a single amount on the receipt line supplies both subtotal and total, with `gst_blank=true` in provenance. Fred rows use their own checks.

**Mixed GST fallback:** If the simple rule fails and GST is positive, a native CH2 invoice can prove GST from its items (`mixed_gst_items=true` in the pack). Each charged item's quantity times its four-place unit price must match its subtotal within one cent. Item GST must be zero or within one cent of 10% of that subtotal. Each subtotal plus GST must equal its line total, and all three sums must match the receipt exactly. Only a fully validated invoice records `gst_items=true`; no item text or amounts enter diagnostics or provenance.

**Known limit:** The fallback refuses mixed credit notes, discounts, freight, OCR text and other suppliers. Missing or unexplained amounts go to exceptions.

**Spike evidence:** 4/4 PDFs classified and fully extracted; the API "ADJUSTMENT NOTE" decoy caught by rule order + negative-total rail; Fred report parses 9 suppliers / 161 lines and reconciles all declared totals.

**Stored per ledger row:** original file hash, extracted markdown, pack id + version, `extraction_method` (`pack` | `llm`), entity. This makes any row re-runnable after a pack fix without re-fetching mail. Owner Y/N and notes are keyed to the business key, not an extraction attempt, so a re-run does not lose them. The promoted code replaces the spike's float money parsing with `Decimal` or integer cents, and every vendor pack gains an explicit version.

**Processing and recovery:** each attachment moves from `discovered` to `archived`, then exactly one terminal state: `ledgered`, `non_ledger` (classified as a statement, remittance, reminder, proforma, `payment_evidence` or other never-ledger class, and handled by its own path), or `exception`. `retryable_failure` is a temporary state that is retried until it becomes one of those three. State transitions and ledger writes are transactional. On restart, the service retries non-terminal and retryable work from the archive; message/attachment identity, file hash and business-key constraints prevent a crash between archive and ledger writes from losing or duplicating a document. Per poll, record counts for messages seen, eligible attachments found, documents archived, ledger rows written, non-ledger documents, exceptions and retryable failures. Eligible attachments must equal `ledgered + non_ledger + exception` once no retryable failures remain. Logs and local notices (email deferred by the owner) use document IDs and safe error categories only, never extracted text or document content.

**Confidence score (per ledger row):** `confidence` (0–100), `confidence_band` (High / Medium / Low) and `confidence_reasons` (short text). The score is computed from deterministic evidence, not from a model's self-report:

- extraction path: pack match scores highest; LLM fallback scores lower and is capped at Medium until the owner confirms it
- text source: a native text layer scores highest; OCR text is capped at Medium until the owner confirms the row, and the OCR engine's per-line scores lower the score further when any key field comes from a low-scoring line
- classification evidence: title-anchored rule match scores higher than a weaker or multi-rule match
- vendor identification: sender address + ABN scores higher than alias-only or unknown sender
- document quality: `text` scores higher than pdf-inspector `mixed`
- extraction completeness: every required field found by the pack, with no field-level fallback
- rail margin: all rail checks pass cleanly; near-misses (for example GST at the edge of tolerance, near-duplicate business key) subtract points
- v1.1: Laya/JEV shadow agreement adds or subtracts points once the comparison shows their confidence is calibrated

A failed rail check is never a low-confidence ledger row; it is an exception. Low confidence means "passed the checks on weaker evidence". Band thresholds are set from the corpus check: the Low band must contain the errors and near-misses, otherwise the weights are adjusted before go-live. The score and reasons are recomputed when a pack is fixed and the row is re-run.

**Planned LLM fallback (NU-11):** Gemini flash (australia-southeast1) for template misses and low-confidence extractions — cents/month at this volume. Output is untrusted and accepted only through the same validation rail. **LLM-extracted rows are flagged `unconfirmed` in the ledger and exceptions view until the owner confirms them or a pack is added.** On a successful fallback the service drafts a candidate pack for the owner to approve, so the fallback shrinks over time.

**OCR stage (only after native text is ruled out):** The owner found a usable text layer in all 10 CH2 PDFs checked. The logo consists of 650 one-pixel-high image strips, causing pdf-inspector to label the files `image_based`. For image-labelled PDFs, the pipeline reads the pages offline with OCR off. If every page reports `native` and the joined markdown contains a word, the pipeline keeps the detected `pdf_type` and confidence, records `pdf_type_overridden=true` and uses native text without an OCR cap. True scans still go to exceptions in normal intake.

- **When it runs:** only when pdf-inspector finds no usable text layer. Documents with a usable text layer never go through OCR, including `mixed` ones such as `example_1`.
- **Engine:** local only, so nothing leaves the machine. If a supplier sends true scans, the owner can compare the opt-in Tesseract and pdf-inspector adapters through the same `OCRBackend` contract (§7). No engine is selected by default.
- **Output:** the OCR text is turned into the same markdown shape as the text path, then goes through the same vendor pack, entity match and validation rail. Packs for OCR-only suppliers use anchors tolerant of OCR misreads (`O`/`0`, `l`/`1`, `S`/`5`, stray spaces in numbers).
- **Safety net:** the arithmetic rail (ex + GST = inc, line sum = total) and the ABN checksum are the checks that catch a misread digit. An OCR-path row that fails any check is an exception, never a ledger row.
- **Flags:** each row stores `text_source` (`native` | `ocr`) and the OCR engine and version, next to `extraction_method`. The owner sees `OCR` in the ledger and pay-run alongside the confidence band.
- **Owner confirmation:** OCR rows stay `unconfirmed` (capped at Medium) until confirmed. Once the supplier has a measured clean record, the owner may choose to lift the cap for that supplier; this is a deliberate setting, never automatic.
- **Not used:** sending the image to a cloud vision model. It would put buyer details outside the machine, so it is excluded unless the owner decides otherwise after §12 review.

**Privacy:** document text stays local except when the LLM fallback runs; then the extracted text of that one document is sent to Gemini. Redact or accept this explicitly at pilot.

## 3. Payment evidence (Step 7)

Step 6 already separates ledger rows marked `owner-evidenced` from payment candidates. Step 7 added the authenticated mailbox path that records this evidence; a workbook answer is not payment evidence. Use synthetic mail for development and tests; live mailbox validation and the sending-address allowlist require owner confirmation (NU-10).

Owner sends/forwards to the invoices mailbox with subject convention:

```
PAID <supplier> <total> [date] [invoice-or-statement ref]
```

plus an optional screenshot (archived as evidence, not parsed). Classification `payment_evidence` → Payments record.

- **The subject line is the data; the screenshot is the evidence.** Screenshots are images, so parsing them would reintroduce the OCR problem. A vision-model read of the screenshot to cross-check the typed amount is an optional later addition, flagged if it disagrees.
- **Matching** requires one supplier alias match. An optional reference restricts matching to the named invoice or statement. Otherwise try an exact open invoice, then a statement closing total, then the sum of all open invoices. Stop on a tie. Never search subsets or allocate across entities.
- **Statement coverage** requires every distinct positive debit reference to resolve to a current eligible invoice with the same amount. The invoices must sum to the closing total. A matching statement with missing, protected or inconsistent debits goes to review. It blocks the all-open fallback because that fallback could silently substitute unrelated invoices. Historical statements remain in this check, so a recurring balance can require an explicit reference.
- **Duplicate evidence** goes to review without another payment or dispute. For unreferenced mail, check exact open invoices first. If none match and an earlier unreferenced owner payment has the same supplier and total, stop before matching statements or summing open invoices unless both payment dates are present and different. Use a reference to identify a new payment in that case. After a UIDVALIDITY reset, a byte-identical replay of successful evidence from an earlier epoch of the same mailbox folder goes to duplicate review before matching.
- **Attachments** on PAID mail never enter document extraction. Only images are archived alongside the manifest. Authentication and subject rejections include the suffix `_documents_ignored` when the message also contained a supported document.
- **Authentication:** require one valid outer `From` address on the configured owner allowlist and an explicit `dmarc=pass` in the topmost outer `Authentication-Results` header whose authserv-id equals the configured receiving provider ID. Ignore all other results, including forwarded copies. Missing settings or failed checks become exceptions.
- **Lifecycle:** an invoice payment state is `unpaid`, `owner-evidenced`, `bank-confirmed`, `partial`, or `disputed`. A PAID email may move a matched invoice to `owner-evidenced`; only allocated bank transactions move it to `bank-confirmed` or `partial`. Ambiguous, reversed or conflicting evidence becomes `disputed`. Payments may allocate across multiple invoices, and an invoice may receive multiple allocations.
- **Authority:** bank match remains authoritative. PAID emails are evidence and matching hints, never proof.

## 4. Reconciliation jobs (kept from rev. 2 — this is the actual product)

- **Statement reconciliation:** extract statement header + every line → match to ledger → five flags (*Reconciled to Statement / Invoice Direct from Supplier / Missing Invoice / Possible Credit / Possible Duplicate*) + balance equation per statement (opening + new − credits − payments = closing ±$0.01).
- **Fred cross-check:** monthly Completed Invoice Summary/Credit Note Details → supplier + invoice # + total vs ledger. Spike already parses the real report; adds `-N` suffix tolerance and `$0.00` lines to the matching rules. ~85% coverage → cross-check, not source of truth. Fred places each document in the month of its **invoice date**, not its due date or terms (an invoice dated the 17th with end-of-month terms appears under the 17th). The cut-off is therefore the invoice date. The output also records received date, so an invoice dated in the report month but received after the report ran is reason-coded `not yet received` rather than treated as missing. Every variance receives one reason: missing invoice, not yet received, amount mismatch, credit mismatch, possible duplicate, supplier mismatch, split `-N` line, or unresolved.
- **Bank matching (Step 5):** the NAB CSV parser and importer were tested with synthetic bytes using an assumed export format; validation against the pilot's actual format is still NU-16. The two supported pilot modes are exact per-invoice amount/reference and one payment allocated across a selected set of open invoices. Direct debits, statement-total matching, reversals and ambiguous candidates go to exceptions until evidence justifies another deterministic mode. Bank transaction identity is account + posted date + amount + bank reference + a per-file occurrence number, so two identical same-day payments stay distinct and re-importing the same file adds nothing. Imported transactions are never silently reallocated.
- **Pay-run sheet (Step 6):** one Dext-style workbook per store and month, grouped by supplier, with due dates, unpaid balances, recommended amounts, statement flags, Confidence and Why, and owner Y/N + notes. The open run keeps its immutable ID across same-month revisions, which never overwrite earlier files. Returned sheets must identify a known revision of the open run; stale or invalid returns are rejected, and old revisions cannot overwrite newer answers. Only the newest revision can finish the run, and only if there are no answer conflicts. Before superseding a prior month's open run, the generator checks its latest issued workbook and imports edits; if the file is missing or cannot be imported, generation stops unless explicitly overridden. The default due window runs through month-end plus three days. Due rows with doubt (such as Low confidence, unconfirmed, possible duplicate, disputed or statement amount mismatch) stay out of the recommendation; unapplied credits go to 'Check first' without netting against the recommendation. 'Paid, awaiting bank' and 'Not due this run' stay out of both totals. Scheduling and the owner-facing trigger are Step 9c, not part of the generator.

## 5. Deliverable format and running it

- **sqlite is the ledger.** Ledger, exceptions and pay-run sheet are **Excel workbooks generated from it** (openpyxl) — the format the owner already works in. The owner never edits the ledger workbook directly; only the pay-run Y/N, notes and the workbook's finish flag are read back. Exceptions store their created time and expose their age; no heavier severity or owner-decision workflow is required. The ledger and exceptions workbooks carry the same Confidence, Band and Why columns with conditional formatting (red/amber/green) and a default sort of lowest confidence first, so month-end review starts with the weakest rows. Colour is always paired with the band text, not used alone.
- Single-machine, single-user: no Sheets/Drive. Revisit only if multi-device access is requested.
- **Non-technical operation (Step 9c):** systemd timers will schedule routine work and generate the monthly pay-run on the 1st. The owner will have a manual trigger (a `PAYRUN` email subject or a desktop shortcut) and a fixed folder for workbooks.
- **Backups (9a):** The nightly command uses the SQLite backup API, then copies archive objects and saves the ingest configuration on an encrypted external USB disk mounted by the owner. Keep the newest 30 complete snapshots plus the last complete snapshot of every UTC calendar month indefinitely to cover at least five years. Never prune archive objects. The secrets file, pay-run workbooks and `fixtures/redacted/` are excluded. Step 9c will address the workbooks and redacted fixtures. Record a verified restore at least quarterly. Aim to restore last night's data and re-poll at most one day of mailbox data. See the [backup guide](docs/backup.md).
- **Monitoring (9b):** The local daily digest will show the last successful poll, attachment disposition counts, unresolved exception count and oldest exception age. Local notices will flag failures and overdue backups. Investigate a missing digest. The owner deferred email delivery. Any future external heartbeat may carry only an alive timestamp and no document content.
- **Secrets:** v1 uses a Gmail app password in a git-ignored owner-only file (`0600` permissions). Record setup and rotation in the runbook and rotate it after suspected exposure or mailbox/security changes.

## 6. Scope — what was cut from rev. 2

| Dropped / deferred | Replacement |
|---|---|
| n8n stack, workflow-as-code, canonical round-trip | single Python service + systemd timer |
| Azure DI + Vertex bake-off, pluggable engine interface | vendor packs + pdf-inspector markdown; LLM fallback only |
| Telegram bot | `PAID …` email + screenshot, with sender authentication |
| Link-fetch / body-only intake | classification *flags* → review queue; build when a real supplier needs it |
| VPS hosting | runs on the existing local machine; revisit at pilot |
| Workspace decision, EzzyBills comparison | deferred — only if extraction gate fails or mail volume demands |
| Xero | later |

Kept at full rigor: supplier master (aliases, ABNs, terms — now seeding the vendor packs), validation rail, statement reconciliation, pay-run sheet, exceptions queue, ≥5-yr retention via mailbox + archive + backup, owner-as-sole-reviewer.

## 7. Validation

- **Gate:** use one frozen local acceptance corpus of about 50 documents (the manifest is the definition), selected by coverage rather than a percentage alone: every pilot supplier layout; at least one statement from each big-3 wholesaler; invoices, credit/adjustment notes and the monthly Fred ODS; image-only documents when OCR is evaluated; and 5–10 deliberate decoys. Gate on **zero silent errors**: every eligible attachment is either correct in the ledger, correctly classified as non-ledger, or in exceptions, with 100% invoice/credit/statement classification. The per-poll counts for eligible attachments must equal `ledgered + non_ledger + exception`, and no retryable failure may remain at the gate. Report the exception rate as the operating cost; failures → vendor pack or rule fix, then re-run.
- **Corpus check (run locally, see §12):** score each key field against the document face in a sheet. There is one corpus, not 50 invoices plus another set: enough invoices to cover every pilot layout, one statement per big-3 wholesaler, representative credits/adjustments, one Fred report and the deliberate decoys. If full layout coverage needs more than 50, the manifest grows; it is frozen before the acceptance run. A supplier without a pack is routed to exceptions and listed as unsupported at go-live.
- **Automated tests:** committed synthetic fixtures defend classification, validation, deduplication, ledger and reconciliation contracts in CI. Redacted real-layout fixtures remain git-ignored in `fixtures/redacted/`, pass `scripts/leak_scan.py`, metadata/image checks and recorded visual review before local use. Tests that specifically need local fixtures may skip clearly, but the equivalent core contract must remain covered by synthetic CI fixtures.
- **End-to-end matrix:** exercise the same invoice attached twice; the same invoice regenerated with different bytes; the same invoice number from two suppliers; a changed total under an existing business key; partial and combined payments; one credit applied to several invoices; a late invoice after month close; a stale pay-run import; and a crash after archiving followed by retry. Also cover corrupt, encrypted, unsupported and multi-attachment inputs as exception/disposition cases.
- **Go-live check:** run mailbox intake against the owner's manual list for at least two weeks **and through one complete month-end Fred reconciliation, NAB import and pay-run cycle**. Every eligible attachment must have one terminal disposition; there must be no silent miss, duplicate payable row or unresolved stale import. The owner confirms all `unconfirmed` rows.
- **CH2 owner check passed:** All 10 original and 10 holdout invoices passed. One statement was correctly refused. Holdout invoices `doc-1`, `doc-7` and `doc-8` shaped the fix and no longer count as unseen. Add a fresh mixed GST invoice, a credit note and an example with a non-zero rebate to the holdout set. This check is not pilot acceptance.

### v1.1 — Laya (or JEV) comparison

Goal: learn what a local typed-decision model adds over the keyword rules, without putting it on the critical path.

- **Design:** put classification behind one function, `classify(markdown) -> (class, confidence)`. v1 uses the rules. v1.1 runs Laya **in shadow** on every document: it logs its class and calibrated confidence, never writes the ledger. Rules stay authoritative until the comparison says otherwise.
- **Input:** page-1 markdown trimmed to Laya's 512-token context. Choice list ≤ ~10 doc classes. Vendor routing stays deterministic; optionally a second shadow task for unknown senders only.
- **Corpus:** the §7 corpus plus the decoys. The four spike docs are not enough; the rules already score 5/5 there, so the interesting cases are the collisions.
- **Measure, per document and per class:** accuracy vs owner-confirmed class; disagreement rate with rules; whether Laya's confidence separates its errors from its hits (calibration); how many docs the rules send to review that Laya would classify correctly; latency per document; install size (~1.7 GB ONNX) and setup effort on the owner's machine.
- **Decision rule (set before running):** promote Laya to arbiter only if it resolves rule collisions or review-queue docs correctly more often than it introduces errors, and the setup is tolerable for a non-technical machine. Otherwise keep rules and record the result.
- **JEV:** a typed-decision model in the same family as Laya (article: thinkfastgroup.com/articles/typesafe-jev-ai-accounting-for-operators). It runs as a second shadow classifier behind the same `classify()` interface and is scored on the same corpus and metrics, giving a three-way comparison: rules vs Laya vs JEV. Its install method, licence and runtime requirements are still to be checked before it is added.
- **Decoys are scored separately.** Report results on the decoy set on its own, because that is where the models can show a difference. Each decoy has an expected class and an expected Low/exception outcome. A decoy that lands in the ledger as High confidence is a failure.
- **Confidence check:** for every approach, compare confidence against correctness. A useful confidence score puts the wrong or ambiguous documents in the Low band.

### OCR engine comparison (parked)

NU-17 is not needed for CH2. Reopen only if a supplier sends true scans with no usable native text. If reopened, the owner compares engines locally:

- **Corpus:** at least 10 true scans from that supplier, spanning different totals, line counts and any credit notes or statements sent as images.
- **Measure per engine:** key-field exact-match (invoice number, date, ABN, ex-GST, GST, total); digit-level misreads; how often the arithmetic rail rejects a misread; how often a wrong value passes the rail (this must be zero); run time per document; install size and setup effort on the owner's machine.
- **Decision rule (set before running):** pick the engine with zero rail-passing wrong values on the corpus. If both pass, pick the one that is easier to install and run. If neither does, those documents go to exceptions for manual entry and the plan is revisited.
- **Fallback to native text:** if the supplier can be asked to send the original PDF with a text layer, that removes the OCR path for them entirely. This is a `needs-user` request (NU-15), not a dependency.
- **Result (NU-17):** Parked. No comparison result recorded and no engine selected.

## 8. Build order and status

A checked item means its implementation is merged on `main`; it does not certify a real mailbox, dataset, bank export or live pay-run. The owner gates in §13 still apply. The §7 acceptance and go-live checks are not marked complete.

- [x] **1. `extract`** (`61f2594`, PR #1) - watched-folder extraction for PDF/ODS/XLSX, classification, versioned vendor packs, entity matching and validation. LLM fallback is a stub; image-only documents go to exceptions. Pilot coverage and acceptance: NU-3, NU-5 to NU-9.
- [x] **2. `ledger`** (`ac2f336`, PR #1) - SQLite ledger, archive and XLSX views, transactional processing states and crash recovery.
- [x] **3. `statements`** (`2ecdacf`, PR #1) - statement extraction, five-flag reconciliation, balance checks and reason-coded Fred month-end variances. Real statement coverage: NU-5 and NU-7.
- [x] **4. `ingest`** (`8a810d3`, `48aaca3`, PR #5) - read-only IMAP polling, idempotent attachment intake, disposition counts and recovery. Live mailbox setup and validation: NU-10. The watched-folder entry point remains available.
- [x] **5. `bank`** (`58981ec`, PR #6) - NAB CSV import, idempotent occurrence-aware transaction identity, exact per-invoice matching and selected multi-invoice allocation. Ambiguous, unmatched and unsupported cases go to exceptions. Pilot export validation: NU-16.
- [x] **6. `payrun`** (`ee0cc71`, PR #9) - per-store workbook generation, immutable run ID and revisions, guarded Y/N + notes import, and prior-month import before rollover. Owner scheduling and the trigger remain Step 9c; live month-end acceptance remains NU-13.
- [x] **7. `evidence`** - authenticated PAID email intake, optional evidence archive and matching to owner-evidenced Payments (see §3). Bank allocations remain authoritative. Live mailbox and trusted sender confirmation: NU-10.
- [x] **8a. `ocr-path`** (`1ac8e5f`, PR #12) - engine-agnostic `ocr(image) -> lines + scores` seam, image-only routing, `text_source`/engine columns, Medium cap + `unconfirmed`, opt-in OCR-tolerant anchors, and the owner-run comparison script `scripts/ocr_compare.py`. No engine is configured, so image-only files still go to exceptions.
- [x] **8b. `ocr-adapters`** - Opt-in `OCRBackend` adapters for Tesseract (system Tesseract and Poppler binaries) and pdf-inspector (offline models), a labels template and an owner runbook in `scripts/README.md`. CI needs no OCR engine setup or new Python dependencies. The owner approved the NU-14 redacted CH2 (Clifford Hallam Healthcare Pty Ltd) pair on 2026-12-24. Those flattened copies are image-only; the originals checked by the owner have native text. The existing `clifford-hallam` pack now uses `ocr_fallback` for receipt-line totals and rejects damaged invoice suffixes. Invoice-number scoring uses the ledger's business key. No engine was selected or enabled for intake.
- [x] **8c. `ch2-native`** - Native CH2 parsing passed the owner's check on 10 original and 10 holdout invoices and correctly refused one statement. `doc-1`, `doc-7` and `doc-8` shaped the fix and are no longer unseen. A fresh mixed GST invoice, a credit note and a non-zero rebate remain outstanding (§7). This is not pilot acceptance. OCR stays disabled.
  Fixed CH2 native totals ending in Markdown or prose while still rejecting extra or split amounts.
  Native CH2 invoices can now pass the mixed GST check using reconciled item lines (§2).
- [ ] **8d. `ocr-enable`** (parked) - Not needed for CH2. Reopen only if a supplier sends true scans. **Needs before run:** NU-17 (parked). Enable an optional local engine for folder and mailbox intake only after a safe owner decision; otherwise keep scans in exceptions.
- [ ] **9a. `backup`** - Nightly ledger, archive and ingest configuration backup and verified restore. Target chosen (NU-12). After merge the owner tests the disk and restore (NU-18).
- [ ] **9b. `digest`** - Local daily digest and failure notices, including failed or overdue backups. Email delivery deferred by the owner.
- [ ] **9c. `ops`** - Pay-run command and owner trigger, systemd units, full owner runbook and backup coverage for pay-run workbooks and `fixtures/redacted/`.
- [ ] **10. `v1.1`** - Laya shadow classifier and comparison report, outside the v1 critical path.

## 9. Repository bootstrap

The Python package, privacy ignore rules and leak-scan script are in place (`3a2de57`, `c12089e`, `61f2594`); synthetic contract tests run in CI. The predecessor repository is a historical reference only. Its closeout (NU-1) and the owner's private storage/deny-list checks (NU-2 and NU-4) are not established by this repository's history.

## 13. Tasks that need the human (`needs-user`)

**Convention.** Any task that only the owner can do is tagged `needs-user` in the task list and the build order. When an assistant reaches one it stops, states exactly what is needed and how to know it is done, and does not substitute invented or placeholder data. A `needs-user` task that blocks others is listed with what it blocks. Each task records its done-check, so it can be closed without ambiguity.

| ID | Task | Done when | Blocks |
|---|---|---|---|
| NU-1 | Close out the predecessor repo: scan its working tree for sensitive data before publishing, save a local Git bundle, push without rewriting history, remove obsolete worktrees, and archive or privatise the remote | Old repo pushed, remote archived or private, and the bundle saved | Predecessor closeout only |
| NU-2 | Create the private documents folder outside the project, on an encrypted disk, owner-only permissions, and add the assistant read-deny rule for it | Folder exists; an assistant read of a test file in it is refused | Every real-document step |
| NU-3 | Choose the pilot store; name the big-3 wholesalers | Written down in the new repo's `CLAUDE.md` | Vendor packs, statements |
| NU-4 | Create the leak-scan deny-list (store name, buyer ABN, bank details, staff names, street, email domains, phone numbers), kept in the private folder | File exists; the scan script runs against it | Anything entering `fixtures/` |
| NU-5 | Assemble the acceptance corpus (about 50 documents) in the private folder: enough invoices to cover every pilot supplier layout, at least one statement per big-3 wholesaler, adjustment/credit notes, the monthly Fred ODS and the agreed decoys | Corpus manifest is frozen, listing each entry by safe ID and document class, with every pilot layout and required class represented and no document contents exposed | Corpus check |
| NU-6 | **Exclude** every document containing patient or customer personal information (for example prescription or dispensing data) | Confirmed none are in the sample | NU-7, all sharing |
| NU-7 | Hand-redact or anonymise the documents that will be shared, per §12.3: replace buyer name, address and ABN, customer account numbers, BSB and bank account numbers, emails, phone numbers, staff names, logos and PDF metadata; keep supplier identity, layout, numbers, dates, lines and totals | Each shared file passes the §12.4 leak scan and a visual check, with the same fake value used for the same real value across all files | Fixtures, pack design |
| NU-8 | Pick 5–10 decoys (or approve the synthetic ones) | List agreed | v1.1 comparison, corpus check |
| NU-9 | Label the corpus: confirm the expected class and key fields for each document in the scoring sheet | Sheet complete | Gate decision |
| NU-10 | Create a Gmail app password, store it in the git-ignored owner-only secrets file, confirm the owner's PAID sending addresses and validate the provider's Authentication-Results format locally | Secrets file exists with `0600` permissions; mailbox connection succeeds; addresses are listed; an owner test message passes the configured authserv-id and DMARC checks. Unsupported provider properties can cause rejection even with a DMARC pass. | `ingest`, `evidence` |
| NU-11 | Confirm a paid, Australian-region Gemini tier and check its data-use terms; create the API credentials | Terms checked and noted; key stored in secrets | LLM fallback |
| NU-12 | Choose the backup target | Done 2027-01-01. The owner chose an encrypted external USB disk. Writability is checked in NU-18. | 9a (choice complete) |
| NU-14 | Provide the redacted CH2 pair for adapter tests. Flatten opaque redactions, strip metadata and follow §12.4. | Both copies pass the leak scan and visual review (owner approved 2026-12-24). The originals checked have native text. | 8b (done) |
| NU-15 | If a supplier sends true scans, ask whether they can send originals with a text layer instead | Answer recorded; if yes, the OCR path for that supplier is retired | Nothing (optional) |
| NU-13 | During the live check, confirm `unconfirmed` rows and compare the ledger with the manual list through at least two weeks and one full month-end Fred/NAB/pay-run cycle | Every eligible attachment has one terminal disposition; no silent miss or duplicate payable row; month-end variances are reason-coded | Go-live |
| NU-16 | Provide a redacted NAB transaction CSV that preserves headers, date/amount/reference formats and includes synthetic or redacted examples of one invoice payment and one combined payment | Local fixture passes §12.4 review; expected allocations are recorded by safe ID | Pilot bank-format validation and live pay-run acceptance |
| NU-17 | **Parked; not needed for CH2.** Reopen only if a supplier sends true scans. The owner installs Tesseract and Poppler and verifies offline models outside the sandbox per the 8b runbook, labels the private scan corpus and runs both engines in the sandbox. | Record only the safe aggregate result in §7: zero rail-passing wrong values with meaningful coverage for the selected engine, or explicitly choose neither. | 8d (parked) |
| NU-18 | After 9a merges, prepare and mount the encrypted USB disk, create `.invoice-backup-target` in the backup folder, run one live backup and restore into an empty folder using the [guide](docs/backup.md). | Both commands report success. Record both results locally. | Go-live |

## 10. Open inputs needed from owner

All of these are `needs-user` tasks; the full list with done-checks is §13.

- Which store pilots; names of the big-3 wholesalers (seed packs + statement layouts)
- Acceptance corpus (about 50 documents) covering every pilot supplier layout and document class, including one statement per big-3 wholesaler (real files stay out of git)
- Gmail app password for the invoices mailbox, stored in an owner-only `0600` secrets file
- Owner's sending address(es) for PAID emails
- Supplier sender roster as it grows (new sender → alias or pack)
- Which 5–10 deliberate decoys to include in the corpus (credit notes titled like invoices, statements mentioned in boilerplate, remittance wording in payment text, proformas, duplicated or multi-part invoice numbers)
- One redacted NAB CSV preserving the pilot's real column and reference formats

## 11. Costs

Near-zero steady state: Gemini fallback ≪ A$1/mo at ~110 docs; everything else local. Optional later: VPS ~A$15/mo.

## 12. Privacy and data handling

**Principle:** share the minimum needed to build and verify the system. Real documents are processed by code on the owner's machine. AI assistants (Claude, Gemini and similar) work from anonymised or synthetic documents and from aggregate results.

### 12.1 Where data can leak

- **AI assistants:** any file an assistant reads, or any text pasted into a chat, is sent to its provider. Assistant session transcripts are also stored locally and indexed by session-search tools.
- **Git:** anything committed, including history.
- **Production LLM fallback (§2):** the extracted text of a document that misses its pack is sent to Gemini.
- **Logs and outputs:** error messages, test output and generated workbooks can contain real values.

### 12.2 Four tiers of data

| Tier | What | Where it lives | Who may read it |
|---|---|---|---|
| Private | Real documents as downloaded, real ledger, archive | A private folder outside the project directory, on an encrypted disk, with owner-only permissions | The service and the owner only. No assistant is pointed at it; add an explicit read-deny rule for that path in the assistant's settings |
| Local redacted | Format-preserving anonymised copies derived from real layouts | Git-ignored `fixtures/redacted/` on the owner's machine, excluded from 9a backup pending 9c | Owner and assistants working locally after §12.4 approval; never git |
| Committed synthetic | Documents created wholly from invented values, including CI contract fixtures and decoys | `fixtures/synthetic/` in the repo | Assistants, git and CI |
| Aggregate | Scoreboards: per-document pass/fail, per-field hit/miss counts, confidence-band counts, error categories | Pasted into chat when needed | Assistants |

### 12.3 What to anonymise, and what to keep

Anonymising everything would defeat sampling: the vendor packs, the ABN rail, the classification rules and the reconciliation matching all depend on real formats. Anonymise by sensitivity, not wholesale.

| Keep as-is (needed, and public or low risk) | Replace with fake values of the same shape |
|---|---|
| Supplier name, supplier ABN (public on the ABN register), layout, labels, headings, fonts | Buyer name, store address, buyer ABN, customer account numbers |
| Invoice and statement numbers, dates, due dates, payment terms | Bank BSB and account numbers, remittance emails, phone numbers, person names |
| Line descriptions, quantities, unit prices, GST, totals (arithmetic must stay consistent) | Logos or images that identify the buyer; PDF metadata (author, creator, title) |

- **Format-preserving, not tokens.** A replacement like `[PIVA_1]` breaks regex anchors and the ABN checksum check. Use fake values with the same shape: same digit count and separators, and a valid-checksum fake ABN where an ABN is replaced.
- **Consistent mapping across the whole set.** The same real buyer, invoice number or amount must map to the same fake value in every document, so statements, invoices, PAID emails and the Fred report still reconcile against each other.
- **Exclude entirely** any document that contains patient or customer personal information (for example prescription or dispensing data). Do not anonymise those; leave them out of the sample.
- **Image-only documents:** a text anonymiser cannot edit them. Redact by drawing opaque boxes over buyer details on the image, flatten the file so the boxes cannot be removed, and strip metadata. Then run OCR on the redacted file and confirm none of the deny-list values come back out. Layout and supplier details stay visible so the pack can still be built.
- **Decoys:** build most from anonymised documents by editing them (credit note titled like an invoice, "statement" in boilerplate, proforma, duplicate or `-2` suffix numbers). Real adjustment notes are only needed for layout.

### 12.4 Checks before a local redacted fixture is used or anything enters the repo/chat

1. Run the anonymiser on a copy in the private folder.
2. Read every output: inspect extracted text and every rendered page. Image content such as logos is not covered by text extraction.
3. Run `scripts/leak_scan.py` against the private deny-list (store name, buyer ABN, bank details, staff names, street, email domains, phone numbers). The deny-list stays in the private folder.
4. Check PDF metadata and embedded images are clean.
5. Record fixture safe ID, supplier, document type, anonymiser version, reviewer and review date in git-ignored `fixtures/redacted/manifest.json`. `leak_scan.py` exit 0 is necessary but does not approve a fixture without this visual-review record.
6. Keep redacted real-layout fixtures and their manifest local and git-ignored. Only wholly synthetic fixtures may enter `fixtures/synthetic/` and git; inspect them before commit and run both `python3 scripts/leak_scan.py` and `python3 scripts/leak_scan.py fixtures/synthetic` as the repository privacy gate (the script scans `fixtures/redacted` by default).

### 12.5 Anonymiser requirements

The current local anonymiser (`example_3_anonimizzato.pdf`) is a start, but on inspection:

- it replaces values with tokens, which breaks the ABN rail and anchors (use format-preserving values);
- it labelled the BSB as `ZIPCODE`, and the supplier ABN as an Italian VAT number (`PIVA`), so the detectors are Italian-tuned;
- the bank account number and an embedded image were still present in the output I could see;
- it replaces supplier details that are public and needed.

Required: an Australian-aware profile (ABN, BSB, account number, phone, address, email), a keep-list for supplier identity, consistent mapping across documents, and an output test: the leak scan in 12.4 must pass.

### 12.6 How the sample is used

- **Verification runs locally.** The service is run on the real sample in the private folder; the owner or the service produces the scoreboard. When a document fails, the failure is reproduced on its anonymised version or a minimal redacted excerpt, and the pack is fixed there.
- **Sample size.** The acceptance corpus (about 50 documents, one frozen manifest) is scored locally. It contains enough invoices to cover every pilot supplier layout, one statement per big-3 wholesaler, representative credit/adjustment notes, the Fred report and 5–10 decoys. Pack design uses one to two local redacted documents per supplier layout; CI uses synthetic equivalents for the core contracts.
- **Production fallback.** Use a paid or enterprise Gemini tier in an Australian region, with data-use terms checked to confirm prompts are not retained or used for training. Do not use a free tier for real documents. Send only the extracted text of the failing document, with buyer details masked where practical.
- **Retention.** Keep real documents only as long as the archive requirement needs. Delete the downloaded test copies when the corpus check is finished.
