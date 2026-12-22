"""Test helper: save made-up mail and take it through the extract and catalog steps, with the code the daily run uses."""
from campaign_tool.records import catalog_new
from campaign_tool.records.run import root_lock


def process(pipeline, inbox=None):
    """Save the mail in ``inbox``, extract every original that is not extracted yet, then catalog it. Returns the catalog codes."""
    if inbox is not None:
        pipeline.ingest_inbox(inbox)
    codes = {}
    with root_lock(pipeline.root.path):
        stage = pipeline._open_stage_run()
        for row in pipeline._query("SELECT sha256 FROM originals WHERE scope!='out_of_scope' ORDER BY first_seen_at,sha256"):
            subject = row["sha256"]
            if pipeline._states(subject)["extract"]["status"] != "done":
                pipeline.stage_extract(subject, stage)
            codes[subject] = catalog_new._catalog_one(pipeline, stage, subject)
        pipeline._close_stage_run({"synthetic": True})
    return codes
