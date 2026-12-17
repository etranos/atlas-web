"""Canonical protocol wording. Changing it is a protocol change.

The study configuration may only override these strings with
``--allow-wording-change`` and a new ``protocol_version``; the wording that
annotators see is frozen with the study in the database.
"""

Q1_TEXT = (
    "Do you think this label accurately represents the economic activity "
    "described in the summary?"
)
Q2_TEXT = (
    "Which of the following labels best describes the economic activity "
    "described in the summary?"
)

RETRIEVAL_RULE = (
    "forced inclusion: the k-1 taxonomy labels with the highest cosine "
    "similarity to the summary embedding, excluding the original Atlas label "
    "ID, plus the original Atlas label (k labels in total); ties broken by "
    "label_id ascending"
)
