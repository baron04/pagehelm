"""Goal ports: an application's index, actor-scoped reads and deterministic resolution.

An adapter describes its entities, fields and pages in an index and answers reads in that
index's own vocabulary; `goal.resolve` turns a typed declaration into facts, aggregates and
page addresses with server code the audit can replay. Turns reach them through the fixed
data read tools (`goal.read_tools`).
"""
