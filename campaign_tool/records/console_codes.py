"""One plain sentence per stage, needs-G and outcome code the run engine emits (DFCON17-03).

The descriptions are fixed text. ``explain`` is shared by the run detail page and any other console page that shows
a code. Safe unmapped codes keep their token with a notification-specific or generic fallback.
"""
import re

CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{2,63}")  # the run report schema's code grammar
NO_DESCRIPTION = "no description yet"

CODES = {
    # run_orchestrator: statuses it sets itself
    "STAGE_DISABLED": "This step is switched off for this update.",
    "NOT_REACHED": "The update ended before this step began.",
    "UPSTREAM_FAILED": "An earlier step failed, so this step was skipped.",
    "RUN_DEADLINE_REACHED": "The update ran out of time before this step could finish.",
    "RUN_INTERRUPTED": "The update was stopped before this step began.",
    "STAGE_SPAWN_FAILED": "This step could not be started.",
    "STAGE_TIMEOUT": "This step took too long and was stopped.",
    "STAGE_CONTAINER_TIMEOUT": "This step ran out of time in its protected space and was stopped.",
    "STAGE_LEFT_PROCESSES": "This step left programs running after it ended, so its result was not trusted.",
    "STAGE_RESULT_INVALID": "This step gave back a result the system could not read.",
    "STAGE_INTERNAL_ERROR": "This step hit an unexpected error.",
    "STAGE_CONFIG_INVALID": "This step's settings are not valid, so it did not run.",
    "STUB_STAGE_BACKEND": "A test stand-in did this step; nothing real was done.",
    "SANDBOX_MARKER_MISSING": "The records folder is missing its safety marker, so the update did not start.",
    "SANDBOX_MARKER_UNSAFE": "The records folder's safety marker is not safe, so the update did not start.",
    "NOTIFY_PENDING": "The summary message had not been sent yet when this report was written.",
    "NOTIFY_SUPPRESSED_ATTENDED": "A person watched this update, so no summary message was sent, as planned.",
    "NOTIFY_FAILED": "The summary message could not be sent.",
    "NOTIFY_HELPER_TIMEOUT": "Sending the summary message took too long, so it was not sent.",
    # sync, delta, adoption
    "SYNC_FAILED": "The latest mail could not be fetched.",
    "SYNC_EXPORT_MISSING": "The saved copy of the mail was not found.",
    "SYNC_STATUS_UNREADABLE": "The saved mail was read, but the note saying when it was last fetched could not be "
                              "read.",
    "SYNC_OFFLINE_SNAPSHOT": "Mail was read from a saved copy; nothing new was fetched.",
    "LEDGER_WAL_PENDING": "Our records list was busy, so this step was skipped for now.",
    "DELTA_REFUSED": "The check for new mail was refused.",
    "DELTA_FAILED": "The check for new mail failed.",
    "DELTA_BLOCKING_CONFLICTS": "New mail does not agree with records we already hold. A person needs to sort it out.",
    "ADOPTION_NOT_CONFIGURED": "Adding new mail to our records is not set up, so nothing was added.",
    "ADOPT_BACKUP_FAILED": "The backup made before adding new mail failed, so nothing was added.",
    "ADOPT_BACKUP_SKIPPED": "No backup was needed because nothing new was going to be added.",
    "ADOPTION_REFUSED": "Adding new mail to our records was refused.",
    "ADOPTION_BLOCKED": "Adding new mail stopped on problems that need a person.",
    "ADOPTION_FAILED": "Adding new mail to our records failed.",
    "ADOPTION_CODED_GAPS": "Some emails could not be added to our records. Each one is noted with the reason.",
    "ADOPTION_IDENTITY_CONFLICT": "An email looks like one we already have, but does not match it.",
    # Accepted = in the classes G agreed to report and move past (mail_adoption.ACCEPTED_GAP_CODES), never a review status.
    "ADOPTION_UNACCEPTED_GAP": "An email could not be added for a reason that is not on the list you agreed to accept. "
                               "Someone still needs to accept that reason or fix the email.",
    "ADOPTION_RECEIPT_GAPS": "Some notes about received mail are incomplete.",
    "MAIL_MARKED_READ": "Saved emails were marked as read in the inbox.",
    "MAIL_SEEN_FAILED": "Some saved emails could not be marked as read this time. The emails are safe.",
    # portal
    "PORTAL_ALLOWLIST_MISSING": "The list of approved records websites is missing, so none was visited.",
    "PORTAL_ALLOWLIST_EXPIRED": "The list of approved records websites has expired, so none was visited.",
    "PORTAL_ALLOWLIST_INVALID": "The list of approved records websites is not valid, so none was visited.",
    "PORTAL_ALLOWLIST_UNSAFE": "The list of approved records websites is not safe to use, so none was visited.",
    "PORTAL_INTAKE_FAILED": "Notices from records websites could not be saved.",
    "PORTAL_NOTICE_UNREADABLE": "A notice from a records website could not be read.",
    "PORTAL_HTTP_404": "A link on an approved records website led to a missing page.",
    "PORTAL_FETCH_BLOCKED": "A link on an approved records website could not be opened.",
    "PORTAL_HOST_NOT_ALLOWLISTED": "A link points at a website that is not on the approved list.",
    "PORTAL_HOST_REFUSED": "A notice was turned away because its website is not on the approved list.",
    "PORTAL_FETCH_DRY_RUN_ONLY": "Downloads from records websites are in practice mode; nothing was downloaded.",
    "PORTAL_DOWNLOAD_PENDING": "Files from records websites are waiting to be downloaded.",
    "PORTAL_LEDGER_PENDING": "Downloaded files are not in our records list yet.",
    "PORTAL_PRESERVE_REVIEW_REQUIRED": "Downloaded files are waiting for a person to check them before a safe copy is "
                                       "kept.",
    "PORTAL_PRESERVE_PENDING": "Downloaded files could not be checked yet, so no safe copy is kept yet.",
    # extract (stage codes, then the per-document outcome codes they come from)
    "EXTRACT_IMPORT_FAILED": "The tools that read documents could not be loaded.",
    "EXTRACT_WORKBOOK_POLICY_INVALID": "The settings for reading spreadsheets are not valid.",
    "EXTRACT_OCR_UNAVAILABLE": "The reader for scanned pages is not available, so scanned pages could not be read.",
    "EXTRACT_OCR_VISION_CONFIG_INVALID": "The settings for reading images are not valid.",
    "EXTRACT_ROOT_NOT_INITIALIZED": "The folder for document text has not been set up yet.",
    "EXTRACT_ROOT_LOCKED": "The folder for document text was in use, so reading documents was skipped for now.",
    "EXTRACT_RUN_FAILED": "Reading documents failed.",
    "EXTRACT_FAILURE_MANIFEST_UNWRITABLE": "The list of documents that could not be read could not be saved.",
    "EXTRACT_LEDGER_BUSY": "Our records list was busy, so reading documents was skipped for now.",
    "EXTRACT_LEDGER_UNREADABLE": "Our records list could not be opened, so no documents were read.",
    "OCR_REVIEW_CHAIN_BROKEN": "The record of checked scanned pages is damaged. A person needs to look at it.",
    "EXTRACT_ALL_ATTEMPTS_FAILED": "No document tried could be read, so the reader itself may be broken.",
    "EXTRACT_NATIVE_PARSER_MISSING": "A program needed to read some kinds of files is not installed.",
    "EXTRACT_DOCUMENT_FAILURES": "Some documents could not be read.",
    "EXTRACT_DECODER_NEEDED": "Some documents need a program to open them that we do not have.",
    "EXTRACT_WORKBOOK_POLICY_REQUIRED": "Some spreadsheets are on hold until someone decides how to read them.",
    "EXTRACT_BACKLOG_DEFERRED": "Some documents were left for a later update.",
    "EXTRACT_CORRUPT_DOCUMENT": "A document is damaged and could not be opened.",
    "EXTRACT_INCOMPLETE": "Only part of a document could be read.",
    "EXTRACT_TIMEOUT": "A document took too long to read.",
    "EXTRACT_NOT_ACCEPTED": "A document was turned away by the rules for which documents we read.",
    "EXTRACT_ERROR": "A document hit an error while being read.",
    "EXTRACT_PRESERVE_PENDING": "A document was read, but a safe copy of the original is not kept yet.",
    "EXTRACT_CATALOG_FLAG_IGNORED": "The update still asks for index cards of new documents. They are not made any more.",
    "EXTRACT_DEFERRED": "A document was left for later because this update had done all the work it may do.",
    "AWAITING_OCR": "A scanned document is waiting to be read.",
    "PARSER_MISSING": "A program needed to read a file is not installed.",
    "CORRUPT_DOCUMENT": "A document is damaged and could not be opened.",
    "WORKBOOK_POLICY_REQUIRED": "A spreadsheet is on hold until someone decides how to read it.",
    "DECODER_NEEDED": "A document needs a program to open it that we do not have.",
    "PRESERVE_PENDING": "A document was read, but a safe copy of the original is not kept yet.",
    "DEFERRED_RUN_BUDGET": "A document was left for later because this update had done all the work it may do.",
    # digest_gates
    "GATES_LEDGER_BUSY": "Our records list was busy, so the summary checks were skipped for now.",
    "GATES_LEDGER_UNREADABLE": "Our records list could not be opened, so the summary checks did not happen.",
    "GATE_BLOCKED": "A check is holding back some findings until a person decides.",
    "GATE_REVIEW_REQUIRED": "New findings are waiting for a person to review them.",
    "GATE_COMPLETED_THIS_RUN": "Checks finished during this update.",
    "GATE_OTHER": "Checks not finished during this update (done earlier or still waiting).",
    # outputs
    "OUTPUTS_LEDGER_BUSY": "Our records list was busy, so the lists and pages were not updated this time.",
    "OUTPUTS_LEDGER_UNREADABLE": "Our records list could not be opened, so the lists and pages were not updated.",
    "OUTPUTS_WRITE_FAILED": "This update's files could not be saved.",
    "OUTPUTS_APPROVAL_QUEUE_UNAVAILABLE": "Reply drafts could not be added to the list for your approval this time.",
    "OUTPUTS_APPROVAL_QUEUE_UNWRITABLE": "Drafts cannot be saved for your approval because their folder cannot be "
                                         "written to. Someone who looks after the system must set the folder up for "
                                         "the records program.",
    "OUTPUTS_UNMATCHED_UNAVAILABLE": "Emails not yet matched to a request could not be listed this time.",
    "OUTPUTS_MODEL_ADVICE_UNAVAILABLE": "The computer's advice summary could not be made this time.",
    "OUTPUTS_REGISTER_UNAVAILABLE": "The list of requests could not be read this time.",
    "OUTPUTS_FOLLOWUP_SETTINGS_INVALID": "The follow-up settings are not valid, so no follow-ups were worked out.",
    "OUTPUTS_FOLLOWUP_CLOCK_UNAVAILABLE": "The date needed for follow-ups was not available this time.",
    "OUTPUTS_GAP_PROPOSALS_UNAVAILABLE": "Suggestions for missing records could not be made this time.",
    "OUTPUTS_NEXT_STEPS_UNAVAILABLE": "The next-steps list could not be made this time.",
    "OUTPUTS_TEXTSTATE_UNAVAILABLE": "The list of which documents have been read could not be made this time.",
    "OUTPUTS_RESPONSE_ITEMS_UNAVAILABLE": "The list of what each agency sent could not be made this time.",
    "OUTPUTS_TIMELINE_UNAVAILABLE": "The request timeline could not be made this time.",
    "OUTPUTS_FOLLOWUP_ENGINE_UNAVAILABLE": "Follow-ups could not be worked out this time.",
    "OUTPUTS_ANALYSIS_READY_UNAVAILABLE": "The list of documents ready to study could not be made this time.",
    # adoption gap codes (DF1117L-06): why a message was held back; accepted gaps never block a run
    "OTHER": "Other emails that could not be added are counted here.",
    "ORIGINAL_SCOPE_UNRESOLVED": "We have not decided yet whether this original belongs to the project. This does not "
                                 "stop the update.",
    "UNSUPPORTED_RFC822_PART": "An email attached inside another email could not be added. This does not stop the "
                               "update.",
    "DELIVERY_STATUS_REPORT": "A bounced-mail notice is listed but not added. This does not stop the update.",
    "ORIGINAL_BYTES_CONFLICT": "We already hold this original, but at a different size.",
    "ORIGINAL_SCOPE_NOT_IN_SCOPE": "Our records already mark this original as outside the project.",
    "ORIGINAL_STORAGE_ELSEWHERE": "We already hold this original in a different place.",
    "SOURCE_UNREADABLE": "The saved email file could not be read.",
    "SOURCE_SIZE_MISMATCH": "A saved file of the email is not the size its note says.",
    "SOURCE_HASH_MISMATCH": "A saved file of the email does not match the fingerprint its note gives.",
    "MIME_PRECHECK_ERROR": "The email could not be checked because its layout could not be read.",
    "CANONICAL_OCCURRENCE_CONFLICT": "Another entry already stands for this email, so it is not added.",
    "QUARANTINED_HASH": "The email or one of its files was set aside earlier, so it is not added.",
    "QUARANTINED_PATH": "The email or one of its files lies at a place that was set aside earlier, so it is not added.",
    "UNLISTED_MIME_ATTACHMENT": "The email holds an attachment that its note does not list.",
    "MISSING_OR_MISMATCHED_MIME_PART": "The note lists an attachment that the email does not hold in that form.",
    "MIME_FILENAME_MISMATCH": "The note gives an attachment another name than the email does.",
    "EXPORT_FILENAME_MISMATCH": "An attachment was saved under another name than the email calls for.",
    "MIME_CONTENT_TYPE_MISMATCH": "The note says an attachment is of another kind than the email does.",
    "INVALID_RECEIPT_SHAPE": "The note about this email does not have the form the system expects.",
    "MAIL_WIRE_RECEIPT_MISMATCH": "The note about this email does not match the email.",
    "RFC822_MISSING_RECEIPT": "The note does not list every part of the email.",
    "RFC822_UNLISTED_RECEIPT": "The note lists a part that the email does not hold.",
    "RFC822_RECEIPT_MISMATCH": "The note describes a part of the email differently than it is.",
    "MAIL_HEADER_BOUND": "The top of the email, with sender and subject, is longer than the system will read.",
    "MAIL_HEADER_IDENTITY_BOUND": "The email's own number is longer than the system will keep.",
    "MAIL_DELTA_IO_OR_LEDGER_ERROR": "A saved file of the email, or our list of files, could not be read.",
    "STAGE_OR_INPUT_REJECTED": "The email could not be added, and the system has no name for the reason.",
    "INVALID_SOURCE_PATH": "The note about this email names a file location that is not valid.",
    "SOURCE_PATH_ESCAPE": "The note about this email names a file outside the saved mail folder.",
    "SOURCE_IS_OUTPUT": "The note about this email names a file inside the system's own output folder.",
    "INVALID_MIME_CONTENT_TYPE": "The email says it holds a kind of content that is not valid.",
    "INVALID_RELATED_CONTAINER": "The email has a group of linked parts that is not valid.",
    "AMBIGUOUS_RELATED_CONTENT_ID": "Two parts of the email have the same label.",
    "INVALID_RELATED_CONTENT_ID": "A part of the email has a label that is not valid.",
    "INVALID_RELATED_START": "The email's pointer to its first linked part is not valid.",
    "MISSING_RELATED_ROOT": "The email's first linked part is missing.",
    "RELATED_ROOT_TYPE_MISMATCH": "The email's first linked part is not the kind it says it is.",
    "INVALID_EML": "The email file cannot be read as an email.",
    "MIME_PART_LIMIT": "The email has more parts than the system will open.",
    "INVALID_MULTIPART_DISPOSITION": "A group of parts in the email is marked in a way that is not valid.",
    "UNSUPPORTED_ATTACHED_MULTIPART_PART": "The email attaches a group of parts the system cannot open.",
    "INVALID_MIME_CONTAINER": "The email's layout is not valid.",
    "INVALID_LEAF_DISPOSITION": "A part of the email is marked in a way that is not valid.",
    "MIME_PAYLOAD_SIZE_LIMIT": "A part of the email is larger than the system will open.",
    "AMBIGUOUS_INLINE_TEXT_PART": "The email has more than one main text, so the right one is unclear.",
    "AMBIGUOUS_INLINE_BODY_PART": "The email has more than one main body, so the right one is unclear.",
}


def explain(code):
    """The fixed sentence or a safe code with its fallback; unsafe tokens are not echoed."""
    if isinstance(code, str) and code in CODES:
        return CODES[code]
    if isinstance(code, str) and CODE_RE.fullmatch(code):
        if code.startswith("NOTIFY_"):
            return "%s: %s" % (code, CODES["NOTIFY_FAILED"])
        return "%s: %s" % (code, NO_DESCRIPTION)
    return "Unrecognised code: %s" % NO_DESCRIPTION


def plain(code):
    """The sentence alone, for the visible page (AGE-3184): never the code; an unmapped code reads as words only."""
    if isinstance(code, str) and code in CODES:
        return CODES[code]
    if isinstance(code, str) and code.startswith("NOTIFY_") and CODE_RE.fullmatch(code):
        return CODES["NOTIFY_FAILED"]
    return "There is no plain description of this yet. The code is under Technical details."
