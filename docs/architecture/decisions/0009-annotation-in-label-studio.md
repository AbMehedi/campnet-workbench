# 9. Annotation in Label Studio CE until the dataset deadline

Date: 2026-12-11
Status: Accepted (maintainer, 2026-12-11; plan `docs/plans/ANN-label-studio-pipeline.md`)
Amends: roadmap order (M2-05b1b onward and M3–M6 paused until 2027-01-25); ADR 0007 (real data
is now viewed by remote annotators from the maintainer's laptop, and images are OCR'd on the
annotators' own laptops)

## Context
A curated, annotated dataset is due on 2027-01-25. The Workbench has ingestion but no
annotation interface (M4), and M4 cannot be built, tested and used for a pilot, a re-pilot and the
main annotation in six weeks. The co-supervisor named Label Studio Community Edition (CE) as the
fallback when the tool falls behind. CE has no roles: every user of an instance can see, edit and
delete every project and annotation. That would break independent annotation, which the agreement
statistics depend on.

## Decision
1. Annotation runs in Label Studio CE until the dataset deadline. The Workbench pauses.
2. **One instance per annotator, plus one for adjudication.** Each has its own database and one
   annotator account. Instances get identical tasks, keyed by our own IDs.
3. The maintainer's laptop is the server. Instances listen on `127.0.0.1` only. Remote annotators
   reach them through Tailscale node sharing of that one machine, never through a public port.
4. Raw exports, images, OCR output, samples and nightly snapshots are write-once files under the
   git-ignored `var/annotation/`. Snapshots are copied off the laptop every night.
5. Image text is OCR'd with EasyOCR (Bangla + English) in runs of 20 images, **on the annotators'
   own laptops** (CPU or GPU). Annotators are team members. Each annotator OCRs and corrects only
   the images assigned to them. Images are fetched from their own Label Studio instance and kept
   only temporarily. A VLM through Ollama is a backup only. No image goes to a cloud provider.
   Raw OCR output is stored as a Label Studio prediction and never edited.
6. **Correction is a mandatory step before annotation.** Each image's text is corrected (or
   confirmed as "no text") before its post can enter annotation, and the scripts enforce this
   gate. The corrected text is then frozen. Later errors are flagged and recorded as new text
   revisions, never edited under existing spans.
7. Agreement, adjudication packs and the dataset are produced by scripts (`annotation/`), not
   inside Label Studio.

## Consequences
- Annotators work independently by construction. The cost is 4 small containers instead of 1.
- Label Studio allows editing a submitted annotation in place. History is kept at daily
  granularity by the snapshots, and each phase's projects are archived when it closes. This is
  weaker than AGENTS.md rule 4 and accepted for this dataset version only.
- No server-side workflow enforcement (rule 5). Isolation and the scripts' rule checks stand in for
  it.
- Availability depends on the laptop (sleep, power, network). Agreed annotation hours and a
  keep-awake inhibitor mitigate it.
- Every raw Apify export is kept, so the Workbench can import the same posts after the deadline.
  The scripts' outputs (OCR, samples, final dataset) carry IDs that map back to Workbench raw
  records.
- Revisit after 2027-01-25: return annotation to the Workbench (M4), or keep Label Studio and build
  the Workbench as the provenance layer only.
