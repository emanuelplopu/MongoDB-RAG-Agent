"""Edge-case registry and smoke-tier corpus.

Every ingestion or retrieval issue the project has hit is one registry entry
(``data/edge_cases/*.json``): what the defect is, where it was found, which
function fabricates a file with that defect, and what the pipeline is expected
to do with it. ``build`` writes those files into a corpus folder with a
manifest of expected outcomes; ``check`` compares a finished ingestion (or the
bare readers) with that manifest.

Nothing here calls a language model or reads real documents.
"""
