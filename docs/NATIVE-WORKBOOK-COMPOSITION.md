# Optional native workbook composition

Trusted startup can explicitly pass a NativeWorkbookPolicy to Pipeline,
install_extraction_validator and ExtractionStageAdapter. There is no
record-selected module, automatic policy enrollment or runtime installation.
The default installed policy still refuses XLSX and Pillow acceptance.

The records run's extract stage (`run_stages extract`) is such a trusted startup.
`--workbook-policy PATH` must come from the operator's root-owned stage plan,
never from a record. It is loaded only through `load_native_workbook_policy`, so
pinned digest, 0400 mode and a single link are required. Any other file fails
the stage with `EXTRACT_WORKBOOK_POLICY_INVALID`, and there is no fallback. With
the policy loaded, `Pipeline.stage_extract` passes a workbook receipt whose only
issue is the reader hold to enrollment. The installed check then qualifies it
under the policy or refuses it, and a refusal is held once as
`WORKBOOK_POLICY_REQUIRED`. The TEST stage plan does not set the flag.

The loader accepts only the exact pinned read-only workbook accounting helper on
AgentOrange. It compiles verified local bytes rather than cached bytecode. The
helper remains private and is neither included in the wheel nor admitted to this
public repository. Byte verification does not grant owner policy authorization;
reviewed installed authority remains a separate activation gate.

The caller preflights every ZIP member and XML byte budget before invoking the
helper through an open read-only ZipFile. Both the legacy v3 qualifier and native
accounting must have empty gaps. Scope labels and counts alone are insufficient.
Formula/order/package qualification holds remain even when accounting has no
gaps. Limits are 80 MiB per worksheet XML part, 16 MiB for other parts, 96 MiB
expanded package, 1024 sheets, and the existing 64 MiB source / 10000-unit
acceptance limits. Workbooks that fit the previous limits keep their row units.
Larger workbooks use `workbook_row_block` units, each with a sheet and inclusive
`row_start`/`row_end`, up to 128 rows and 128 KiB of text. Each text line is one
row of `[column, original cell type, value]` tuples; column numbers are one-based.
The compact path counts at most 101,000 rows, including any sparse placeholders.
It retains the 64 MiB derived cap and has a workbook-only 64 MiB source receipt
cap. Nothing past a bound is enrolled as a prefix. Analysis export writes a sheet
and row citation for each row or emits no text with `EXPORT_TEXT_TOO_LARGE`.
Structured detectors do not read row blocks: each block stays unresolved there
with `workbook_row_block_unsupported`, so normalization is never called complete.

The adapter independently reruns the installed openpyxl reader on original CAS
bytes and checks exact units, component versions and source-bound totals.
openpyxl and et-xmlfile distribution metadata and source files enter the runtime
binding. Row text uses the existing intake.folder.js serializer, preserving cell
list order, spacing and the literal '[]' representation for empty serialized
rows. The coverage denominator is serialized native rows, not informative text
or an expanded worksheet grid. Empty sheets remain explicit sheet units.
Explicit blank cells (a `<c>` element with no value, inline string or formula,
which Excel writes for formatted empty cells) are counted by the helper per
sheet and reconcile as cells the reader does not emit: the reader's valued cells
must equal the serialized cells minus the explicit blanks. A row the reader
fills in for a row number missing below the last serialized row reconciles only
when the row units are exactly rows 1..`grid_row_extent` and enough of them are
empty to cover the missing rows. Any other sparse placeholder is held, and both
counts stay in the receipt's native accounting. Formula-bearing workbooks remain held.

The pinned helper (`COMPONENT_SHA256`) also accepts, in `xl/workbook.xml` and
`xl/styles.xml` only, the exact non-cell bookkeeping tags current Excel writes
(markup-compatibility `AlternateContent`/`Choice`, `x15ac:absPath`,
`xr:revisionPtr`, `x14:slicerStyles`, `x15:timelineStyles`). Such a tag may
only wrap other tags from that list. Any other foreign tag, or SpreadsheetML
inside one, still holds as `workbook_native_part_namespace_unqualified`.

It also accepts the metadata parts a SharePoint library adds beside the sheets
(`customXml/item<N>.xml`, `customXml/itemProps<N>.xml`, their `.rels`, and
`docProps/custom.xml`) and `[trash]/<4 digits>.dat`, the leftover of a deleted
part. None of these holds sheet rows. SpreadsheetML inside one, or a metadata
part declared with a spreadsheet content type, holds as
`workbook_metadata_part_unqualified`. A relationship or content-type declaration
that names a leftover holds as `workbook_deleted_part_referenced`, and a repeated,
malformed or unknown content-type declaration holds as `workbook_content_types_unqualified`. Its size
limits match the reader's: 80 MiB for worksheet XML, 16 MiB for any other part,
96 MiB in total. It also stops parsing a part at 6,000,000 XML elements.

It also accepts the print setup Excel saves beside a sheet
(`xl/printerSettings/printerSettings<N>.bin`, a binary printer blob that is
never parsed) and a sheet's `.rels` that links to nothing but such a part. A
printer part declared as any other content type holds as
`workbook_content_types_unqualified`; a sheet link to anything else (a web
link, drawing, comment or missing part) holds as
`workbook_package_part_unqualified`, as every other unknown part does.

The pinned helper accepts at most 256 disjoint horizontal merges per sheet,
each spanning at most 256 columns in one row. The direct worksheet row must
contain one unambiguous anchor with a verified style. Covered cells must be
absent or structurally blank numeric cells with verified style indexes and no
payload. Vertical, overlapping, ambiguous, or value-bearing covered ranges
remain held. Native accounting still counts the serialized cells unchanged.

It also accepts Excel's list of threaded-comment authors (`xl/persons/person.xml`)
when that list is empty. A list that names anyone, and any comment part, remain
held.

Hidden/veryHidden states and the complete structural accounting remain in the
content envelope. Boolean false review flags mean no approval granted. Native
qualification never grants semantic, visual, legal or independent approval.
The known cached-values/object reader issue is retained and only reconciled for
this narrow native-row policy; other extraction issues remain blocking.

Completed older extraction states are not automatically reused under these new
versions. Controlled extract/dependent invalidation and publication authority
revocation are deployment prerequisites; historical receipts remain immutable.
Synthetic helper stubs and testing_runner results are explicitly test-only.
Actual pinned private-helper composition must be qualified locally on
AgentOrange, with trusted non-test preservation and authority verified separately.
