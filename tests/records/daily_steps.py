"""Test helper: save made-up mail and take it through the extract step, with the code the daily run uses."""
from campaign_tool.records.run import root_lock


def process(pipeline, inbox=None):
    """Save the mail in ``inbox`` and extract every original that is not extracted yet. Returns {original: extract result}."""
    if inbox is not None:
        pipeline.ingest_inbox(inbox)
    with root_lock(pipeline.root.path):
        stage = pipeline._open_stage_run()
        results = {row["sha256"]: pipeline.stage_extract(row["sha256"], stage) for row in pipeline._query(
            "SELECT sha256 FROM originals JOIN stage_state ON original_sha256=sha256 WHERE stage='extract' AND status!='done' "
            "AND scope!='out_of_scope' ORDER BY first_seen_at,sha256")}
        pipeline._close_stage_run({"synthetic": True})
    return results


def states(pipeline, subject):
    """{stage: row} of one original."""
    return {row["stage"]: row for row in pipeline._query("SELECT * FROM stage_state WHERE original_sha256=?", (subject,))}
