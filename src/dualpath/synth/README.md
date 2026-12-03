# Synthetic document dataset

Fully fictional, reproducible documents for extraction benchmarking, regression tests and application
development. Everything is generated locally. Nothing here calls AWS. Every page carries a
"SYNTHETIC SAMPLE - FICTIONAL DATA - NOT AN OFFICIAL RECORD" banner, footer and watermark.

## Commands

```bash
# full dataset (defaults: 100 students, 30 dev, 15+15 eval, 20 paired x 5 profiles, 10 stress)
uv run dualpath synth generate --out data/synthetic/v1 --seed 2026 --workers 6
# smaller or larger: every count is an argument
uv run dualpath synth generate --out data/synthetic/small --students 20 --dev 5 --eval-familiar 3 \
    --eval-unseen 3 --paired 4 --stress 2 --paired-profiles digital typical_scan poor_scan
# contact sheet for chosen documents and profiles
uv run dualpath synth sheet data/synthetic/v1 --docs S0001-2-T1 --profiles digital typical_scan camera_capture \
    --dest /tmp/sheet.png
# augmentation demo: one page under every profile, field boxes in red
uv run python -m dualpath.synth.augment /tmp/profiles.png
# local, free benchmark on the generated configs (PDF text layer and Tesseract)
uv run dualpath run data/synthetic/v1/configs/documents-paired.yaml
uv run dualpath evaluate data/synthetic/v1/configs/documents-paired.yaml
uv run dualpath report data/synthetic/v1/configs/documents-paired.yaml   # includes "By tag" tables
# oracle check: each document's own ground truth scored as a prediction must be perfect
uv run python -c "from dualpath.synth.oracle import oracle_metrics as o; print(o('data/synthetic/v1/configs/documents-dev.yaml', '/tmp/oracle')['all']['normalized_accuracy'])"
```

Config tags (per document): split, layout (familiar or unseen), profile, template, family, doc_type, `ops` (every
augmentation op that fired on the document; list-valued, so slices overlap and are observational, not controlled)
and `dpi_bucket` (lowest effective dpi). A controlled single-op ablation set is not generated yet.

The same seed and arguments reproduce byte-identical page images and ground truth (`tests/test_synth_dataset.py`).
Generated data goes under `data/` (git-ignored). The generator, templates and profiles are tracked.

## Data shapes

- `records.Student`: the canonical record, generated first. It holds identity, school, terms with per-period marks,
  finals, attempted and earned credits and quality points, and cumulative GPA (unweighted and weighted). It also
  holds class rank, ACT and Accuplacer attempts, the application, an optional recommendation, and a `Scenario`
  that says what is deliberately blank, redacted, masked or conflicting.
- `render.Doc` / `Page`: the drawing canvas. A template records every value it shows through `Page.value`,
  `label_value`, `choice`, `signature`, `seal` or a table cell with a locator. The ground truth is built from
  those calls (the displayed string, its page and its box in PDF points), so it cannot differ from the page.
  `tests/test_synth_templates.py` checks every typed value against the PDF text inside its box. It also checks
  that redacted values never reach the text layer, and that the repo's `validate` arithmetic passes.
- `augment.augment_page(image, dpi, fields, profile, seed)`: degrades one page image. Every geometric op is one
  composed homography applied to the image and the field boxes. Occluders such as redaction boxes, sticky notes,
  stamps, punches and annotations go into an opacity map. Each field gets `visible` (0..1) and a `cause`.
- `GroundTruth.observable(visibility)`: the record as seen after augmentation. A field under 0.5 visible becomes
  `illegible` and needs_review, or `redacted` when a redaction box hid it. A field 0.5-0.95 visible keeps its value
  and is flagged needs_review, so the `excluding_needs_review` metrics drop it. A hidden course name stays as the
  row's alignment key (value kept, needs_review). The source truth stays unchanged beside it.

## Ground-truth conventions

- Values are verbatim as printed. Marks print as `90`, `A` or `90/A`. Dates are numeric or month-name, and
  `normalize.py` parses both.
- When attempted and earned credit are both printed, a course's `credit` is `"attempted/earned"`, with evidence
  `composite` and a box covering both cells. In-progress rows record attempted credit only.
- One GT term per visual block. A semester layout has two blocks per school year, and `school_year` is the
  alignment key. Subject-grouped transcripts still record one term per school year, with no label.
- ACT `percentile` is the composite national percentile only. The 2025 rule (composite = mean of English, Math
  and Reading; Science optional from 2025-09) is applied by test date.
- The ACT percentiles and Accuplacer scores are smooth fictional approximations, not published norms.
- Packets put documents in a fixed order and merge their ground truth by field, with the transcript first. On a
  conflict the higher-priority value wins, the others become `alternatives`, and the field is flagged
  needs_review.
- `meta.json` annotations label `redacted`, `masked`, `intentionally_blank`, `conflict` and `in_progress` values.

## Templates (15)

None of the public sources we found licenses reuse, so every template is an independent design built from
general layout conventions. No real names, logos, form numbers or form wording are used. Sources and usage notes
are kept in the private research notes (`docs/synthetic-template-research.md`, untracked).

| id | family | page | split use | structure |
|---|---|---|---|---|
| T1-sis-year | transcript | letter | familiar | One bordered table per school year: period marks, final, attempted and earned credit, quality points. Term totals line, cumulative box (unweighted and weighted GPA), rank, registrar signature and seal. Repeats headers on continuation pages. |
| T2-semester-columns | transcript | legal | familiar | Fall/Spring blocks flowing in two page columns. Abbreviated names, letter grades, one credit column, semester GPA, light rules only. |
| T3-landscape-grid | transcript | letter landscape | familiar | Grade 9-12 panels side by side, plus an optional grade-8 strip. Numeric finals, credits, per-year totals, diploma pathway, seal. |
| T4-mono-chrono | transcript | letter | held out | Line-printer look: monospace text, no borders, term codes, TERM and CUM running totals, repeated page headers, IP status column. |
| T5-subject-grouped | transcript | letter | held out | Grouped by subject area, with year and grade columns. Summary panel (weighted and unweighted GPA, rank) before the course sections. Subject subtotals. |
| A1-boxed-two-page | app_academic | letter | familiar | Boxed fields with corner labels, a course request table, term checkboxes, and a counselor certification on page 2. |
| A2-underline-dense | app_academic | letter | familiar | One page of label-and-underline fields in two columns, radio circles, and a counselor block. |
| A3-numbered-grid | app_academic | legal | held out | Numbered sections with dark bars and grid cells. DOB in split MM/DD/YYYY cells. |
| C1-cte-program-checklist | app_cte | letter | familiar | Checklist of CTE programs, a course table, and a CTE coordinator sign-off. |
| C2-cte-landscape | app_cte | letter landscape | held out | Three panels: Student, Program & Course, Approvals. |
| R1-act-student-report | act_report | letter | familiar | Most recent attempt. Subject rows with bars, score ranges, per-subject rank, a highlighted composite and a composite-rule note. |
| R2-act-score-history | act_report | letter landscape | held out | One row per attempt, with the percentile at the far right, and a highest-score summary box. |
| R3-accuplacer-isr | accuplacer_report | letter | familiar (only layout) | One panel per test taken, with a large scaled score (200-300). |
| S1-counselor-recommendation | supplemental | letter | familiar | Rating grid with checkboxes, overall choice, handwritten GPA box, signature. |
| S2-teacher-letter | supplemental | A4 | held out | Letterhead and prose letter, with values as separate text runs. |

Variation covered:
- Single-, two- and three-panel layouts.
- Grid, ruled and borderless tables.
- Grouping by year, by semester and by subject.
- Final marks as number, letter or both.
- Separate attempted and earned credits versus earned-only.
- Weighted and unweighted GPA placement.
- Course codes and abbreviated names.
- Multi-page transcripts with repeated headers.
- Checkboxes, radio circles and handwritten entries (jittered glyph images with no text layer).
- Synthetic scribble signatures and seals.
- Portrait and landscape; letter, legal and A4.
- Missing, masked, redacted, conflicting and in-progress values.

## Quality profiles (`profiles.yaml`)

| profile | what it models |
|---|---|
| digital | Born-digital PDF with a text layer. Kept as the PDF itself. |
| clean_scan | 300 dpi gray, rotation up to ±0.4°, light JPEG. |
| typical_scan | 200-300 dpi gray. Rotation up to ±1.5°, mild blur, JPEG 70-90, brightness, contrast and gamma, light noise, occasional stamp, note, punch, edge or sharpening. |
| poor_scan | 150-200 dpi. Rotation up to ±3°, skew, blur and motion blur, JPEG 40-70 with recompression, resolution reduction, threshold or adaptive threshold, photocopy, speckle, fading, fold, punches, stamps, notes. |
| camera_capture | RGB phone photo. Perspective, rotation up to ±6°, occasional 90/180/270 orientation, uneven light, shadow, discoloration, blur, oversharpening, JPEG, slight crop. |
| stress_test | 100-150 dpi. The upper end of poor scans and camera captures, plus sticky-note obstructions, redaction boxes and cropping. Hidden fields are recorded in observable truth. |

Ops fire probabilistically in a fixed stage order: paper → geometry → light → optics → sensor → tone →
compression. Each variant's `meta.json` records every op with its sampled parameters, the homography, the render
dpi, the effective dpi and per-field visibility. Preprocessing (deskew, orientation correction, denoising, contrast, thresholding, tiling) is deliberately not
part of augmentation, and a configurable preprocessing step is **not implemented yet**. When it is added, it should
be a pipeline step that writes derived page images and leaves the originals untouched, so its effect can be
benchmarked per model. Derived images need their own cloud-gate decision.

## Splits and experimental validity

Students are partitioned before anything is rendered:

| split | students | templates | profiles |
|---|---|---|---|
| dev | 30 | familiar | packet-level mix: digital 15%, clean 25%, typical 35%, poor 10%, camera 15%; 25% mixed per document |
| eval_familiar | 15 | familiar | as dev |
| eval_unseen | 15 | held out where the family has one | as dev |
| paired | 20 | familiar | every document under digital, clean, typical, poor and camera |
| stress | 10 | familiar | stress_test |
| spare | 10 | none | rosters only |

- No student, document or augmented copy appears in two splits (`tests/test_synth_dataset.py`).
- Tune prompts and parsers on dev only. eval_* is held out: score on it rarely, and never iterate against it.
- Accuplacer has one layout, so eval_unseen packets use it as a familiar layout. The per-document `layout` tag
  keeps that visible.

## Output layout

```
dataset.json                      manifest: generator version, git commit, plan, splits, templates, counts, all ids
students/S0001.json               canonical record (source truth) + split
documents/<doc>/source.pdf        original PDF; source_truth.json; boxes.json (pt); meta.json (template, seed, annotations)
variants/<doc>.<profile>/         pages/p001.png (or document.pdf for digital); ground_truth.json (observable); meta.json
packets/<student>-<profile>/      pages/ (hard links to variant pages), ground_truth.json (merged), meta.json (page provenance)
rosters/                          gpa_roster.csv, act_roster.csv, accuplacer_roster.csv, rosters.xlsx
configs/                          documents-{dev,eval,paired,stress}.yaml, packets-*.yaml, with per-document tags
contact_sheets/                   paired-<student>.png (profiles side by side), stress.png
```

Generated documents have no `cloud-approved.json`, so every AWS step refuses them. A dataset becomes eligible for
cloud benchmarking only after a quality review and a deliberate privacy-gate decision.

## Limitations and assumptions

- **Handwriting.** Jittered italic glyphs from bundled DejaVu fonts. This is print-style rather than cursive, so it
  is easier than real handwriting. Signatures are random curves, and annotations are short notes or marks.
- **Visibility.** It measures geometric coverage, not legibility. Blur, thresholding or fading can make a fully
  "visible" field unreadable, and that is not recorded. Use the OCR-by-profile tables as a readability proxy.
- **Scale.** 15 templates are far fewer than real-world layouts. eval_unseen measures transfer to 6 held-out
  layouts, not to arbitrary documents.
- **Values.** Grades, GPAs, ranks, ACT and Accuplacer values are internally consistent but statistically
  simplistic. Percentile curves and score distributions are fictional approximations.
- **Fictional placeholders.** State codes are fictional (XS, XN, XW). ZIP codes are random five-digit numbers.
  Phone numbers use 555-01xx, SSNs use area 000, and e-mail uses example.org.
- **No institution rules.** No eligibility rules are modelled. Course-request and program choices are random and
  imply nothing about any institution.
- **Packet rasterization.** Digital documents inside packets are rasterized at 200 dpi. Use the per-document
  digital variants to compare text-layer extraction.
